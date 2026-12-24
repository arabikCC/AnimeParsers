import requests
try:
    import lxml
except ImportError:
    LXML_WORKS = False
else:
    LXML_WORKS = True
import json
import re
import time
import warnings
from bs4 import BeautifulSoup as Soup
from base64 import b64decode

try:
    from . import errors # Импорт если библиотека установлена
    from .internal_tools import TTLCache, KodikDomainManager
except ImportError:
    import errors # Импорт если библиотека не установлена и файл лежит локально
    from internal_tools import TTLCache, KodikDomainManager

# Предкомпилированные регулярки для извлечения данных видео со страницы плеера
_RE_VINFO_TYPE = re.compile(r"vInfo\.type\s*=\s*['\"]([^'\"]+)['\"]")
_RE_VINFO_HASH = re.compile(r"vInfo\.hash\s*=\s*['\"]([^'\"]+)['\"]")
_RE_VINFO_ID = re.compile(r"vInfo\.id\s*=\s*['\"]([^'\"]+)['\"]")
_RE_PLAYER_SCRIPT = re.compile(r"<script[^>]+src=['\"]([^'\"]*/app\.[a-z]+\.[^'\"]*\.js)['\"]")
_RE_DIRECT_MEDIA = re.compile(r"/(seria|video)/(\d+)/([a-fA-F0-9]+)")
_RE_AJAX_ATOB = re.compile(r'url:\s*atob\(["\']([^"\']+)["\']\)')
_RE_AJAX_STR = re.compile(r'url:\s*["\']([A-Za-z0-9+/=]+)["\']')
_RE_SERIAL_SERIES_BOX = re.compile(r'<div[^>]*class=["\'][^"\']*serial-series-box[^"\']*["\'][^>]*>(.*?)</div>', re.S)
_RE_OPTION_VALUE_0 = re.compile(r'<option[^>]*\bvalue=["\']0["\']')

# Предрасчитанные таблицы Цезаря для быстрого C-level декодирования ссылок через str.translate
_ALPHA_UPPER = "ABCDEFGHIJKLMNOPQRSTUVWXYZ"
_ALPHA_LOWER = "abcdefghijklmnopqrstuvwxyz"
_ALPHA_BOTH = _ALPHA_UPPER + _ALPHA_LOWER
_CIPHER_TABLES = tuple(
    str.maketrans(
        _ALPHA_BOTH,
        _ALPHA_UPPER[rot:] + _ALPHA_UPPER[:rot] + _ALPHA_LOWER[rot:] + _ALPHA_LOWER[:rot],
    )
    for rot in range(26)
)

PROXY_LINK_WARNING = (
    'Получена прокси-ссылка (/s/m/). Kodik отдает такие ссылки для зарубежных IP, VPN и датацентров. '
    'HLS (m3u8) по ней работает, но прямое скачивание .mp4 недоступно. '
    'Для получения прямых ссылок используйте резидентный прокси РФ/СНГ: '
    'KodikParser(token="...", proxy="socks5://user:pass@host:port")'
)

class KodikParser:
    """
    Парсер для плеера Kodik
    """
    _DEFAULT_POST_LINK = "/ftor"
    _URL_PARAMS_TTL = 21600  # 6 часов (подпись urlParams действует ~36 часов)
    _shared_post_links = TTLCache(maxsize=64, ttl=86400)
    _shared_url_params: dict[str, tuple[dict, float]] = {}
    _shared_crypt_step: int | None = None

    def __init__(self, token: str|None = None, use_lxml: bool = False, validate_token: bool = True, proxy: str|None = None, use_cache: bool = False, cache_ttl: int = 3600, cache_maxsize: int = 100, timeout: float = 15.0) -> None:
        """
        :token: токен kodik для поиска по его базе. Если не указан будет произведена попытка автоматического получения токена
        :use_lxml: использовать lxml парсер (в некоторых случаях lxml может не работать)
        :validate_token: валидация токена (по умолчанию True). Проверяет все функции парсера на наличие ошибки по токену.
        :proxy: прокси для обхода геобана (прим: 'socks5://user:pass@host:port' или 'http://host:port')
        :use_cache: кэшировать запросы в памяти (LRU + TTL)
        :cache_ttl: время жизни элемента в кэше в секундах (по умолчанию 3600)
        :cache_maxsize: максимальный размер кэша (по умолчанию 100)
        :timeout: таймаут HTTP-запросов в секундах (по умолчанию 15.0)
        """
        if token is None:
            token = KodikParser.get_token() # Попытка получения токена автоматически
        self.TOKEN = token
        self.proxies = {"http": proxy, "https": proxy} if proxy else None
        self.timeout = timeout
        # Постоянная сессия: переиспользует TCP/TLS соединения (keep-alive) между запросами
        self.session = requests.Session()
        self.use_cache = use_cache
        if not LXML_WORKS and use_lxml:
            raise ImportWarning('Параметр use_lxml установлен в true, однако при попытке импорта lxml произошла ошибка')
        self.USE_LXML = use_lxml
        self._crypt_step = None
        self._search_fast_path_available = True
        self.domain_manager = KodikDomainManager()
        # Фоновое обновление зеркал без блокировки старта (~440ms -> 0ms)
        self.domain_manager.update_in_background(proxies=self.proxies)
        self._cached_post_link = TTLCache(maxsize=cache_maxsize, ttl=cache_ttl) if use_cache else {}
        self._cached_link_to_info = TTLCache(maxsize=cache_maxsize, ttl=cache_ttl) if use_cache else {}
        self._cached_iframe_html = TTLCache(maxsize=cache_maxsize, ttl=cache_ttl) if use_cache else {}
        self._cached_episodes = TTLCache(maxsize=cache_maxsize, ttl=cache_ttl) if use_cache else {}
        if validate_token and not self.validate_token():
            raise errors.TokenError("Ошибка валидации токена. Одна или несколько функций недоступны с данным токеном. "\
                                    "Чтобы пропустить валидацию, укажите параметр validate_token=False")

    def close(self) -> None:
        """Закрывает постоянную HTTP-сессию"""
        self.session.close()

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.close()

    @property
    def player_domain(self) -> str:
        """Текущий активный домен плеера (например, 'kodikplayer.com')"""
        return self.domain_manager.get_player_domain()

    def normalize_player_url(self, url: str) -> str:
        """Нормализует URL, заменяя любые устаревшие зеркала кодика на актуальный домен"""
        return self.domain_manager.normalize_url(url)

    def _get(self, url: str, **kwargs) -> requests.Response:
        """GET через постоянную сессию (keep-alive) с учетом прокси и таймаута"""
        kwargs.setdefault("proxies", self.proxies)
        kwargs.setdefault("timeout", self.timeout)
        return self.session.get(url, **kwargs)

    def _post(self, url: str, **kwargs) -> requests.Response:
        """POST через постоянную сессию (keep-alive) с учетом прокси и таймаута"""
        kwargs.setdefault("proxies", self.proxies)
        kwargs.setdefault("timeout", self.timeout)
        return self.session.post(url, **kwargs)

    def _cache_url_params(self, url_params: dict) -> None:
        if isinstance(url_params, dict) and url_params.get("d_sign") and url_params.get("pd_sign") and url_params.get("ref_sign"):
            KodikParser._shared_url_params[self.player_domain] = (url_params, time.time())

    def _get_cached_url_params(self) -> dict | None:
        entry = KodikParser._shared_url_params.get(self.player_domain)
        if entry is None:
            return None
        params, ts = entry
        if time.time() - ts > KodikParser._URL_PARAMS_TTL:
            KodikParser._shared_url_params.pop(self.player_domain, None)
            return None
        return params

    def _invalidate_cached_url_params(self) -> None:
        KodikParser._shared_url_params.pop(self.player_domain, None)

    @staticmethod
    def _parse_post_link_from_js(js_text: str) -> str:
        cache_pos = js_text.find("cache:!1")
        if cache_pos != -1:
            ajax_pos = js_text.rfind("$.ajax", 0, cache_pos)
            if ajax_pos != -1:
                chunk = js_text[ajax_pos:cache_pos]
                m = _RE_AJAX_ATOB.search(chunk) or _RE_AJAX_STR.search(chunk)
                if m:
                    return b64decode(m.group(1).encode()).decode()
        url = js_text[js_text.find("$.ajax") + 30 : js_text.find("cache:!1") - 3]
        return b64decode(url.encode()).decode()

    @staticmethod
    def _build_get_player_url(token: str, id: str, id_type: str, translation_id: str | None = None) -> str:
        if id_type == "shikimori":
            serv = f"https://kodik-api.com/get-player?title=Player&hasPlayer=false&url=https%3A%2F%2Fkodikdb.com%2Ffind-player%3FshikimoriID%3D{id}&token={token}&shikimoriID={id}"
        elif id_type == "kinopoisk":
            serv = f"https://kodik-api.com/get-player?title=Player&hasPlayer=false&url=https%3A%2F%2Fkodikdb.com%2Ffind-player%3FkinopoiskID%3D{id}&token={token}&kinopoiskID={id}"
        elif id_type == "imdb":
            imdb_id = id if "tt" in id else f"tt{id}"
            serv = f"https://kodik-api.com/get-player?title=Player&hasPlayer=false&url=https%3A%2F%2Fkodikdb.com%2Ffind-player%3FimdbID%3D{imdb_id}&token={token}&imdbID={imdb_id}"
        elif id_type == "mdl":
            serv = f"https://kodik-api.com/get-player?title=Player&hasPlayer=false&url=https%3A%2F%2Fkodikdb.com%2Ffind-player%3FmdlID%3D{id}&token={token}&mdlID={id}"
        elif id_type == "kodik":
            serv = f"https://kodik-api.com/get-player?title=Player&hasPlayer=false&url=https%3A%2F%2Fkodikdb.com%2Ffind-player%3FID%3D{id}&token={token}&ID={id}"
        elif id_type == "worldart_animation":
            serv = f"https://kodik-api.com/get-player?title=Player&hasPlayer=false&url=https%3A%2F%2Fkodikdb.com%2Ffind-player%3Fworldart_animation_id%3D{id}&token={token}&worldart_animation_id={id}"
        elif id_type == "worldart_cinema":
            serv = f"https://kodik-api.com/get-player?title=Player&hasPlayer=false&url=https%3A%2F%2Fkodikdb.com%2Ffind-player%3Fworldart_cinema_id%3D{id}&token={token}&worldart_cinema_id={id}"
        else:
            raise ValueError("Неизвестный тип id")
        if translation_id and translation_id != "0" and id_type != "kodik":
            serv += f"&translationID={translation_id}"
        return serv

    @staticmethod
    def _build_search_episodes_payload(id: str, id_type: str, translation_id: str) -> dict | None:
        if id_type == "kodik":
            # При указанном translation_id на kodik id может требоваться переключение озвучки из iframe
            if translation_id != "0":
                return None
            key, val = "id", id
        elif id_type == "imdb":
            key, val = "imdb_id", id if "tt" in id else f"tt{id}"
        elif id_type in ("shikimori", "kinopoisk", "mdl", "worldart_animation", "worldart_cinema"):
            key, val = f"{id_type}_id", id
        else:
            return None
        payload = {
            key: val,
            "with_episodes": "true",
            "with_material_data": "false",
            "limit": 1,
        }
        if translation_id != "0":
            payload["translation_id"] = translation_id
        return payload

    @staticmethod
    def _build_compact_episode_map(results: list[dict]) -> tuple[dict[str, tuple[str, str, str]], tuple[str, str, str] | None] | None:
        if not results:
            return None
        item = results[0]
        seasons = item.get("seasons")
        if not seasons:
            m = _RE_DIRECT_MEDIA.search(item.get("link", ""))
            return ({}, (m.group(1), m.group(2), m.group(3))) if m else None

        # Выбираем основной сезон: '1', либо last_season (не '0'), либо первый ненулевой сезон
        season_data = None
        if "1" in seasons:
            season_data = seasons["1"]
        else:
            last_s = str(item.get("last_season", ""))
            if last_s and last_s != "0" and last_s in seasons:
                season_data = seasons[last_s]
            else:
                for k, v in seasons.items():
                    if k != "0":
                        season_data = v
                        break
                if season_data is None:
                    season_data = next(iter(seasons.values()))

        episodes = season_data.get("episodes") if isinstance(season_data, dict) else None
        if not isinstance(episodes, dict):
            return None
        ep_map: dict[str, tuple[str, str, str]] = {}
        for ep_key, ep_entry in episodes.items():
            ep_link = ep_entry.get("link", "") if isinstance(ep_entry, dict) else str(ep_entry)
            m = _RE_DIRECT_MEDIA.search(ep_link)
            if m:
                ep_map[str(ep_key)] = (m.group(1), m.group(2), m.group(3))
        return (ep_map, None)

    @staticmethod
    def _extract_media_from_search_results(results: list[dict], seria_num: int) -> tuple[str, str, str] | None:
        compact = KodikParser._build_compact_episode_map(results)
        if compact is None:
            return None
        ep_map, fallback = compact
        return fallback if fallback is not None else ep_map.get(str(seria_num))

    @staticmethod
    def _lookup_media_in_compact_map(compact: tuple[dict[str, tuple[str, str, str]], tuple[str, str, str] | None] | None, seria_num: int) -> tuple[str, str, str] | None:
        if compact is None:
            return None
        ep_map, fallback = compact
        return fallback if fallback is not None else ep_map.get(str(seria_num))

    @staticmethod
    def _has_serial_episode_zero(html: str) -> bool:
        if 'value="0"' not in html and "value='0'" not in html:
            return False
        m_box = _RE_SERIAL_SERIES_BOX.search(html)
        if m_box:
            return bool(_RE_OPTION_VALUE_0.search(m_box.group(1)))
        return False

    @staticmethod
    def _decrypt_link(string: str, preferred_step: int | None = None) -> tuple[str, int]:
        candidates: list[int] = []
        for step in (preferred_step, KodikParser._shared_crypt_step):
            if step is not None and 0 <= step < 26 and step not in candidates:
                candidates.append(step)
        for rot in range(26):
            if rot not in candidates:
                candidates.append(rot)

        for rot in candidates:
            crypted_url = string.translate(_CIPHER_TABLES[rot])
            padding = (-len(crypted_url)) % 4
            if padding:
                crypted_url += "=" * padding
            try:
                result = b64decode(crypted_url).decode("utf-8")
            except (ValueError, UnicodeDecodeError):
                continue
            if "mp4:hls:manifest" in result:
                KodikParser._shared_crypt_step = rot
                return result, rot
        raise errors.DecryptionFailure

    def api_request(self, endpoint: str, filters: dict = {}, parameters: dict = {}) -> dict:
        """
        Запрос к апи кодика по указанным фильтрам и параметрам. Требует токен.
        Более полная документация в файле KODIK_API.md (см. репозиторий https://github.com/YaNesyTortiK/AnimeParsers)
        
        :endpoint: Эндпоинт для запроса (search, list, translations)
        :filters: Фильтры (по умолчанию {})
        :parameters: Дополнительные параметры (по умолчанию {})

        Возвращает неизмененный ответ сервера.
        """
        if endpoint not in ['search', 'list', 'translations']:
            raise errors.PostArgumentsError(f'Неизвестный эндпоинт. Ожидался один из "search", "list", "translations". Получен: "{endpoint}"')
        if self.TOKEN is None:
            raise errors.TokenError('Токен kodik не указан')
        
        payload = {"token": self.TOKEN}
        for item, val in filters.items():
            payload[item] = val
        for item, val in parameters.items():
            payload[item] = val

        url = f"https://kodik-api.com/{endpoint}"
        data = self._post(url, data=payload)
        
        try:
            data = data.json()
        except Exception as ex:
            if data.status_code != 200:
                raise errors.ServiceError(f'Произошла ошибка при запросе к kodik api. Ожидался код "200", получен: "{data.status_code}"')
            raise errors.ServiceError(f"Произошла ошибка при запросе к kodik api. Ожидался ответ json, при попытке получения произошла непредвиденная ошибка: {ex}")
        
        if 'error' in data.keys() and data['error'] == 'Отсутствует или неверный токен':
            raise errors.TokenError('Отсутствует или неверный токен')
        elif 'error' in data.keys():
            raise errors.ServiceError(f"Произошла ошибка при запросе к kodik api. Ошибка: {data['error']}")
        
        if data['total'] == 0:
            raise errors.NoResults('Сервер вернул ответ с пустым списком результатов.')
        return data

    def base_search(self, title: str, limit: int = 50, include_material_data: bool = True, anime_status: str|None = None, strict: bool = False) -> dict:
        """
        ### Для использования требуется токен kodik
        Прямой запрос к базе кодика без дополнительных преобразований

        :title: Название аниме / фильма / сериала
        :limit: Верхнее ограничение количества ответов
        :include_material_data: Добавлять в ответ дополнительные данные о сериале
        :anime_status: Статус выхода аниме (доступно: released, ongoing, None - если ищется не аниме или любой статус)
        :strict: Исключение названий далеких от оригинального

        Возвращает словарь следующего вида (на запрос 'Наруто'):
        Некоторые параметры могут отличаться в зависимости от типа/состояния контента
        {
            "time": "18ms",
            "total": 50,
            "results": [
                {
                    "id": "movie-20609",
                    "type": "anime",
                    "link": "//kodik.info/video/20609/e8fd5bc1190b7eb1ee1a3e1c3aec5f62/720p",
                    "title": "Наруто 4",
                    "title_orig": "Gekijô-ban Naruto shippûden",
                    "other_title": "Наруто (фильм четвёртый) - Смерть Наруто / Наруто: Ураганные Хроники - Адепты Тёмного царства",
                    "translation": {
                        "id": 767,
                        "title": "SHIZA Project",
                        "type": "voice"
                    },
                    "year": 2007,
                    "kinopoisk_id": "283418",
                    "imdb_id": "tt0988982",
                    "worldart_link": "http://www.world-art.ru/animation/animation.php?id=6476",
                    "shikimori_id": "2472",
                    "quality": "BDRip 720p",
                    "camrip": false,
                    "lgbt": false,
                    "blocked_countries": [],
                    "created_at": "2018-01-21T13:18:37Z",
                    "updated_at": "2019-11-16T22:13:46Z",
                    "screenshots": [
                        "https://i.kodik.biz/screenshots/video/20609/1.jpg",
                        "https://i.kodik.biz/screenshots/video/20609/2.jpg",
                        "https://i.kodik.biz/screenshots/video/20609/3.jpg",
                        "https://i.kodik.biz/screenshots/video/20609/4.jpg",
                        "https://i.kodik.biz/screenshots/video/20609/5.jpg"
                    ]
                },
                ...
            ],
        }
        """
        try:
            payload = {
                "title": title + ' ' if strict else title, # Хз почему, но если не добавить этот пробел, результатов не будет. \_(=-=)_/
                "limit": limit,
                "with_material_data": 'true' if include_material_data else 'false',
                "strict": 'true' if strict else 'false'
            }
            if anime_status in ['released', 'ongoing']:
                payload['anime_status'] = anime_status
            data = self.api_request(
                'search',
                payload
            )
        except errors.NoResults:
            raise errors.NoResults(f'По запросу "{title}" ничего не найдено')
        return data
    
    def base_search_by_id(self, id: str, id_type: str, limit: int = 50, include_material_data: bool = True) -> dict:
        """
        ### Для использования требуется токен kodik
        Прямой запрос к базе кодика без дополнительных преобразований

        :id: id аниме на одном из сайтов
        :id_type: с какого сайта id (возможные: shikimori, kinopoisk, imdb, mdl, kodik, worldart_animation, worldart_cinema) (Для кодика нужно указывать в формате: serial-1234 / movie-1234)
        :limit: Верхнее ограничение количества ответов
        :include_material_data: Добавлять в ответ дополнительные данные о сериале

        Возвращает словарь следующего вида (на запрос 'Наруто'):
        Некоторые параметры могут отличаться в зависимости от типа/состояния контента
        {
            "time": "18ms",
            "total": 50,
            "results": [
                {
                    "id": "movie-20609",
                    "type": "anime",
                    "link": "//kodik.info/video/20609/e8fd5bc1190b7eb1ee1a3e1c3aec5f62/720p",
                    "title": "Наруто 4",
                    "title_orig": "Gekijô-ban Naruto shippûden",
                    "other_title": "Наруто (фильм четвёртый) - Смерть Наруто / Наруто: Ураганные Хроники - Адепты Тёмного царства",
                    "translation": {
                        "id": 767,
                        "title": "SHIZA Project",
                        "type": "voice"
                    },
                    "year": 2007,
                    "kinopoisk_id": "283418",
                    "imdb_id": "tt0988982",
                    "worldart_link": "http://www.world-art.ru/animation/animation.php?id=6476",
                    "shikimori_id": "2472",
                    "quality": "BDRip 720p",
                    "camrip": false,
                    "lgbt": false,
                    "blocked_countries": [],
                    "created_at": "2018-01-21T13:18:37Z",
                    "updated_at": "2019-11-16T22:13:46Z",
                    "screenshots": [
                        "https://i.kodik.biz/screenshots/video/20609/1.jpg",
                        "https://i.kodik.biz/screenshots/video/20609/2.jpg",
                        "https://i.kodik.biz/screenshots/video/20609/3.jpg",
                        "https://i.kodik.biz/screenshots/video/20609/4.jpg",
                        "https://i.kodik.biz/screenshots/video/20609/5.jpg"
                    ]
                },
                ...
            ],
        }
        """
        if id_type not in ['shikimori', 'kinopoisk', 'imdb', 'kodik', 'mdl', 'worldart_animation', 'worldart_cinema']:
            raise errors.PostArgumentsError(f'Поддерживаются только id shikimori, kinopoisk, imdb, mdl, kodik, worldart_animation, worldart_cinema. Получено: {id_type}')
        try:
            if id_type == 'imdb' and 'tt' not in id:
                id = 'tt'+id
            data = self.api_request(
                'search',
                {
                    f"{id_type}_id": id,
                    "limit": limit,
                    "with_material_data": 'true' if include_material_data else 'false'
                }
            )
        except errors.NoResults:
            raise errors.NoResults(f'По id {id_type} "{id}" ничего не найдено')
        return data
    
    def get_list(self, limit_per_page: int = 50, pages_to_parse: int = 1, include_material_data: bool = True, anime_status: str|None = None, only_anime: bool = False, start_from: str|None = None) -> tuple[list[dict],str]:
        """
        Получение случайного списка аниме от кодика (скорее всего это будут онгоинги)
        ### Для использования требуется токен kodik

        :limit_per_page: Ограничение на количество результатов на запрос(страницу), не все элементы в списке будут аниме (по умолчанию 50)
        :pages_to_parse: Ограничение на количество страниц для обработки (каждая страница - отдельный запрос) (по умолчанию 1)
        :include_material_data: Добавление дополнительных данных (необязательно, по умолчанию True)
        :anime_status: Статус выхода аниме (доступно: released, ongoing, None - если ищется не аниме или любой статус)
        :only_anime: Возвращать только варианты аниме (тип anime или anime-serial) (по умолчанию False)
        :start_from: Поиск следующих страниц по заданному id (id возвращается вторым элементом кортежа) (по умолчанию None)

        Возвращает кортеж из списка словарей и id страницы:
        (
            [
            {
                "title": "Название",
                "type": "тип мультимедиа (anime, film, ...)",
                "year": "Год выпуска фильма",
                "screenshots": [
                    "ссылки на скриншоты"
                ],
                "shikimori_id": "Id шикимори, если нет - None",
                "kinopoisk_id": "Id кинопоиска, если нет - None",
                "imdb_id": "Id imdb, если нет - None",
                "worldart_link": "ссылка на worldart, если нет - None",
                "additional_data": {
                    "Здесь будут находится все остальные данные выданные кодиком, не связанные с отдельным переводом"
                },
                "material_data": { 
                    "Здесь будут все данные о сериале имеющиеся у кодика. (None если указан параметр include_material_data=False)
                    В том числе оценки на шикимори, статус выхода, даты анонсов, выхода, все возможные названия, жанры, студии и многое другое."
                },
                "link": "ссылка на kodik.info (Пример: //kodik.info/video/20609/e8fd5bc1190b7eb1ee1a3e1c3aec5f62/720p)"
            },
            ],
            "next_page_id": "id следующей страницы (для последовательного парсинга нескольких страниц) (может быть None, если след. страниц нет)"
        )
        """
        results = []
        next_page = start_from
        payload = {
            "token": self.TOKEN,
            "limit": limit_per_page,
            "with_material_data": 'true' if include_material_data else 'false'
        }
        if anime_status in ['released', 'ongoing']:
            payload['anime_status'] = anime_status
        for _ in range(pages_to_parse):
            if next_page != None:
                payload['next'] = next_page
            try:
                data = self.api_request(
                    'list',
                    payload
                )
            except errors.NoResults:
                data = {'results': []}
            if 'next_page' in data.keys():
                next_page = data['next_page'][data['next_page'].rfind('=')+1:]
            else:
                next_page = None
            results += data['results']
        return (self._prettify_data(results, only_anime=only_anime), next_page)
    
    def search(self, title: str, limit: int|None = None, include_material_data: bool = True, anime_status: str|None = None, strict: bool = False, only_anime: bool = False) -> list:
        """
        ### Для использования требуется токен kodik
        Получение только самых основных данных о сериале.
        Для получения всех данных воспользуйтесь функцией base_search

        :title: Название аниме / фильма / сериала
        :limit: Верхнее ограничение количества ответов для base_search (необязательно)
        :include_material_data: Добавление дополнительных данных (необязательно, по умолчанию True)
        :anime_status: Статус выхода аниме (доступно: released, ongoing, None - если ищется не аниме или любой статус)
        :strict: Исключение названий далеких от оригинального
        :only_anime: Возвращать только варианты аниме (тип anime или anime-serial) (по умолчанию False)

        Возвращает список словарей в следующем виде:
        [
        {
            "title": "Название",
            "type": "тип мультимедиа (anime, film, ...)",
            "year": "Год выпуска фильма",
            "screenshots": [
                "ссылки на скриншоты"
            ],
            "shikimori_id": "Id шикимори, если нет - None",
            "kinopoisk_id": "Id кинопоиска, если нет - None",
            "imdb_id": "Id imdb, если нет - None",
            "worldart_link": "ссылка на worldart, если нет - None",
            "additional_data": {
                "Здесь будут находится все остальные данные выданные кодиком, не связанные с отдельным переводом"
            },
            "material_data": { 
                "Здесь будут все данные о сериале имеющиеся у кодика. (None если указан параметр include_material_data=False)
                В том числе оценки на шикимори, статус выхода, даты анонсов, выхода, все возможные названия, жанры, студии и многое другое."
            },
            "link": "ссылка на kodik.info (Пример: //kodik.info/video/20609/e8fd5bc1190b7eb1ee1a3e1c3aec5f62/720p)"
        },
        ...
        ]
        """
        if limit is None:
            search_data = self.base_search(title, include_material_data=include_material_data, anime_status=anime_status, strict=strict)
        else:
            search_data = self.base_search(title, limit, include_material_data=include_material_data, anime_status=anime_status, strict=strict)
        return self._prettify_data(search_data['results'], only_anime=only_anime)
    
    def search_by_id(self, id: str, id_type: str, limit: int|None = None) -> list:
        """
        ### Для использования требуется токен kodik
        Получение только самых основных данных о сериале.
        Для получения всех данных воспользуйтесь функцией base_search

        :id: id аниме на одном из сайтов
        :id_type: с какого сайта id (возможные: shikimori, kinopoisk, imdb, mdl, kodik, worldart_animation, worldart_cinema) (Для кодика нужно указывать в формате: serial-1234 / movie-1234)
        :limit: Верхнее ограничение количества ответов для base_search (необязательно)

        Возвращает список словарей в следующем виде:
        [
        {
            "title": "Название",
            "type": "тип мультимедиа (anime, film, ...)",
            "year": "Год выпуска фильма",
            "screenshots": [
                "ссылки на скриншоты"
            ],
            "shikimori_id": "Id шикимори, если нет - None",
            "kinopoisk_id": "Id кинопоиска, если нет - None",
            "imdb_id": "Id imdb, если нет - None",
            "worldart_link": "ссылка на worldart, если нет - None",
            "additional_data": {
                "Здесь будут находится все остальные данные выданные кодиком, не связанные с отдельным переводом"
            },
            "material_data": { 
                "Здесь будут все данные о сериале имеющиеся у кодика. (None если указан параметр include_material_data=False)
                В том числе оценки на шикимори, статус выхода, даты анонсов, выхода, все возможные названия, жанры, студии и многое другое."
            },
            "link": "ссылка на kodik.info (Пример: //kodik.info/video/20609/e8fd5bc1190b7eb1ee1a3e1c3aec5f62/720p)"
        },
        ...
        ]
        """
        if type(id) == int:
            id = str(id)
        elif type(id) != str:
            raise ValueError(f'Для id ожидался тип str, получен "{type(id)}"')

        if limit is None:
            search_data = self.base_search_by_id(id, id_type, include_material_data=True)
        else:
            search_data = self.base_search_by_id(id, id_type, limit, include_material_data=True)
        return self._prettify_data(search_data['results'])
    
    def _prettify_data(self, results: list[dict], only_anime: bool = False) -> list[dict]:
        """
        Превращает полученные данные от запроса кодику в удобный вариант словаря

        :results: список словарей (response['results'] в json'е от кодика)
        :only_anime: Возвращать только варианты аниме (тип anime или anime-serial) (по умолчанию False)
        """
        data = []
        added_titles = []
        for res in results:
            if only_anime and res['type'] not in ['anime-serial', 'anime']:
                continue
            if res['title'] not in added_titles:
                additional_data = {}
                for k, i in res.items():
                    if k not in ['title', 'type', 'year', 'screenshots', 'translation',
                                 'shikimori_id', 'kinopoisk_id', 'imdb_id', 'worldart_link',
                                 'id', 'link', 'title_orig', 'other_title', 'created_at', 
                                 'updated_at', 'quality', 'material_data', 'link']:
                        additional_data[k] = i
                
                data.append({
                    'title': res['title'],
                    'title_orig': res['title_orig'],
                    'other_title': res['other_title'] if 'other_title' in res.keys() else None,
                    'type': res['type'],
                    'year': res['year'],
                    'screenshots': res['screenshots'],
                    'shikimori_id': res['shikimori_id'] if 'shikimori_id' in res.keys() else None,
                    'kinopoisk_id': res['kinopoisk_id'] if 'kinopoisk_id' in res.keys() else None,
                    'imdb_id': res['imdb_id'] if 'imdb_id' in res.keys() else None,
                    'worldart_link': res['worldart_link'] if 'worldart_link' in res.keys() else None,
                    'additional_data': additional_data,
                    'material_data': res['material_data'] if 'material_data' in res.keys() else None,
                    'link': res['link']
                })
                added_titles.append(res['title'])
        return data
    
    def translations(self, id: str, id_type: str) -> list:
        """
        ### Для использования требуется токен kodik
        Возвращает список переводов для медиафайла по id.

        :id: id медиа
        :id_type: тип id (возможные: shikimori, kinopoisk, imdb, mdl, kodik, worldart_animation, worldart_cinema) (Для кодика нужно указывать в формате: serial-1234 / movie-1234)

        Пример возвращаемого:
        [
            {
                'id': id перевода/субтитров/озвучки
                'type': тип (voice/subtitles)
                'name': Имя автора озвучки/субтитров
            },
            ...
        ]
        """
        return self.get_info(id, id_type)['translations']
    
    def series_count(self, id: str, id_type: str) -> int:
        """
        ### Для использования требуется токен kodik
        Возвращает количество серий для медиафайла по id.

        :id: id медиа
        :id_type: тип id (возможные: shikimori, kinopoisk, imdb, mdl, kodik, worldart_animation, worldart_cinema) (Для кодика нужно указывать в формате: serial-1234 / movie-1234)
        """
        return self.get_info(id, id_type)['series_count']

    def get_embed_link(self, id: str, id_type: str, https: bool = True, translation_id: str | None = None) -> str:
        """
        ### Для использования требуется токен kodik
        Получить ссылку на embed.

        :id: id медиа
        :id_type: тип id (возможные: shikimori, kinopoisk, imdb, mdl, kodik, worldart_animation, worldart_cinema) (Для кодика нужно указывать в формате: serial-1234 / movie-1234)
        :https: устанавливает будет ли в полученной ссылке https:// или http:// (По умолчанию True)
        :translation_id: опциональный id озвучки/субтитров для получения ссылки сразу на нужный перевод

        Пример возвращаемой embed ссылки: https://kodikplayer.com/serial/73959/68e2e57cb95f7fb93655637acaca26c2/720p
        """
        if self.TOKEN is None:
            raise errors.TokenError('Токен kodik не указан')

        tr_key = str(translation_id) if translation_id is not None and str(translation_id) not in ("", "0") and id_type != "kodik" else None
        cache_key = f"{id}_{id_type}_{https}_{tr_key}" if tr_key else f"{id}_{id_type}_{https}"
        if self.use_cache and cache_key in self._cached_link_to_info:
            return self._cached_link_to_info[cache_key]

        serv = self._build_get_player_url(self.TOKEN, id, id_type, tr_key)
        data = self._get(serv)
        try:
            data = data.json()
        except Exception as ex:
            if data.status_code != 200:
                raise errors.ServiceError(f'Произошла ошибка при запросе к kodik api. Ожидался код "200", получен: "{data.status_code}"')
            raise errors.ServiceError(f"Произошла ошибка при запросе к kodik api. Ожидался ответ json, при попытке получения произошла непредвиденная ошибка: {ex}")
        
        if 'error' in data.keys() and data['error'] == 'Отсутствует или неверный токен':
            raise errors.TokenError('Отсутствует или неверный токен')
        elif 'error' in data.keys():
            raise errors.ServiceError(f"Произошла ошибка при запросе к kodik api. Ошибка: {data['error']}")
        if not data['found']:
            raise errors.NoResults(f'Нет данных по {id_type} id "{id}"')
        if 'http' in data['link'][0:5]:
            result_link = data['link'] if https else data['link'].replace('https://', 'http://')
        else:
            result_link = 'https:'+data['link'] if https else 'http:'+data['link']
            
        result_link = self.normalize_player_url(result_link)
        if self.use_cache:
            self._cached_link_to_info[cache_key] = result_link
        return result_link
    
    def get_info(self, id: str, id_type: str) -> dict:
        """
        ### Для использования требуется токен kodik

        :id: id медиа
        :id_type: тип id (возможные: shikimori, kinopoisk, imdb, mdl, kodik, worldart_animation, worldart_cinema) (Для кодика нужно указывать в формате: serial-1234 / movie-1234)
        
        Возвращает данные:
        {
            'series_count': количество серий (если серий нет/фильм значение будет 0)
            'translations': [
                {
                    'id': id перевода/субтитров/озвучки
                    'type': тип (voice/subtitles)
                    'name': Имя автора озвучки/субтитров
                    'series_range': (Первый доступный эпизод, последний доступный эпизод)
                },
                ...
            ]
        }
        """
        if type(id) == int:
            id = str(id)
        elif type(id) != str:
            raise ValueError(f'Для id ожидался тип str, получен "{type(id)}"')
    
        link = self.get_embed_link(id, id_type)
        return self.get_info_from_embed(link)

    def get_info_from_embed(self, embed_link: str) -> dict:
        """
        ### Для использования требуется токен kodik

        Получает информацию по embed ссылке.
        Пример embed ссылки: https://kodikplayer.com/serial/73959/68e2e57cb95f7fb93655637acaca26c2/720p

        Возвращает данные:
        {
            'series_count': количество серий (если серий нет/фильм значение будет 0)
            'translations': [
                {
                    'id': id перевода/субтитров/озвучки
                    'type': тип (voice/subtitles)
                    'name': Имя автора озвучки/субтитров
                    'series_range': (Первый доступный эпизод, последний доступный эпизод)
                },
                ...
            ]
        }
        """
        embed_link = self.normalize_player_url(embed_link)
        if self.use_cache and embed_link in self._cached_iframe_html:
            data = self._cached_iframe_html[embed_link]
        else:
            resp = self._get(embed_link)
            if resp.status_code != 200:
                raise errors.ServiceError(f'Произошла ошибка при запросе. Ожидался код "200", получен: "{resp.status_code}"')
            try:
                data = resp.text
            except Exception as ex:
                raise errors.ServiceError(f"Произошла ошибка при запросе. Ожидался ответ текстового вида, при попытке получения произошла непредвиденная ошибка: {ex}")
            if self.use_cache:
                self._cached_iframe_html[embed_link] = data
            if "urlParams" in data:
                try:
                    self._cache_url_params(self._extract_url_params(data))
                except Exception:
                    pass

        soup = Soup(data, 'lxml') if self.USE_LXML else Soup(data, 'html.parser')

        self._check_promo_error(data, soup, use_lxml=self.USE_LXML)
        if self._is_serial(embed_link):
            series_box = soup.find("div", {"class": "serial-series-box"})
            series_select = series_box.find("select") if series_box is not None else None
            series_count = len(series_select.find_all("option")) if series_select is not None else 0
            try:
                translations_div = soup.find("div", {"class": "serial-translations-box"}).find("select").find_all("option")
            except AttributeError:
                translations_div = None
            return {
                'series_count': series_count,
                'translations': self._generate_translations_dict(translations_div)
            }
        elif self._is_video(embed_link):
            series_count = 0
            try:
                translations_div = soup.find("div", {"class": "movie-translations-box"}).find("select").find_all("option")
            except AttributeError:
                translations_div = None
            return {
                'series_count': series_count,
                'translations': self._generate_translations_dict(translations_div)
            }
        else:
            raise errors.UnexpectedBehavior('Ссылка на данные не была распознана как ссылка на сериал или фильм')

    @staticmethod
    def _check_promo_error(html: str, soup: Soup | None = None, use_lxml: bool = False) -> None:
        if "promo-error" not in html:
            return
        if soup is None:
            soup = Soup(html, "lxml") if use_lxml else Soup(html, "html.parser")
        if soup.find("div", {"class": "promo-error"}):
            msg = m.text if (m := soup.find("div", {"class": "message"})) else None
            err_code = m.text if (m := soup.find("div", {"class": "error-code"})) else None
            if msg == "Видео запрещено к просмотру в данной стране":
                raise errors.ContentBlocked(f"Произошла ошибка. Ожидался плеер, получено сообщение об ошибке: \"{msg}\". Код ошибки: \"{err_code}\". Проверьте что запрос выполняется из страны в которой плеер работает.")
            raise errors.UnexpectedBehavior(f"Произошла ошибка. Ожидался плеер, получено сообщение об ошибке: \"{msg}\". Код ошибки: \"{err_code}\".")

    @staticmethod
    def _extract_url_params(html: str) -> dict:
        idx = html.find("urlParams")
        if idx == -1:
            raise errors.UnexpectedBehavior("На странице плеера Kodik не найден блок urlParams")
        tail = html[idx + 13 :]
        semi = tail.find(";")
        if semi <= 0:
            raise errors.UnexpectedBehavior("Не удалось разобрать блок urlParams на странице плеера Kodik")
        try:
            return json.loads(tail[: semi - 1])
        except Exception as ex:
            raise errors.UnexpectedBehavior(f"Ошибка парсинга urlParams: {ex}") from ex

    @staticmethod
    def _find_translation_media(soup: Soup, box_class: str, translation_id: str) -> tuple[str | None, str | None, bool]:
        box = soup.find("div", {"class": box_class})
        container = box.find("select") if box is not None else None
        if container is None:
            return None, None, False
        for translation in container.find_all("option"):
            ids = translation.get_attribute_list("data-id")
            if ids and ids[0] == translation_id:
                hashes = translation.get_attribute_list("data-media-hash")
                media_ids = translation.get_attribute_list("data-media-id")
                return (
                    media_ids[0] if media_ids else None,
                    hashes[0] if hashes else None,
                    True,
                )
        return None, None, True

    def _resolve_target_url(self, link: str, soup: Soup, seria_num: int, translation_id: str) -> str | None:
        """
        Определяет URL конкретной серии/озвучки на основе embed link и его HTML.
        Возвращает None, если исходная страница уже соответствует запросу.
        """
        if self._is_serial(link):
            if translation_id != "0":
                media_id, media_hash, has_box = KodikParser._find_translation_media(
                    soup, "serial-translations-box", translation_id
                )
                if has_box:
                    if not media_id or not media_hash:
                        raise errors.NoResults(
                            f'Озвучка с id "{translation_id}" не найдена для сериала'
                        )
                    return (
                        f"https://{self.player_domain}/serial/{media_id}/{media_hash}/720p"
                        f"?min_age=16&first_url=false&season=1&episode={seria_num}"
                    )
            # Единственная озвучка (нет serial-translations-box) или translation_id == "0":
            # запрашиваем нужную серию напрямую по embed link
            if seria_num != 0:
                sep = "&" if "?" in link else "?"
                return f"{link}{sep}min_age=16&first_url=false&season=1&episode={seria_num}"
            series_box = soup.find("div", {"class": "serial-series-box"})
            series_select = series_box.find("select") if series_box is not None else None
            if series_select is not None and series_select.find("option", {"value": "0"}) is not None:
                sep = "&" if "?" in link else "?"
                return f"{link}{sep}min_age=16&first_url=false&season=1&episode=0"
            return None

        if self._is_video(link):
            if translation_id != "0":
                media_id, media_hash, has_box = KodikParser._find_translation_media(
                    soup, "movie-translations-box", translation_id
                )
                if has_box:
                    if not media_id or not media_hash:
                        raise errors.NoResults(
                            f'Озвучка с id "{translation_id}" не найдена для фильма'
                        )
                    return (
                        f"https://{self.player_domain}/video/{media_id}/{media_hash}/720p"
                        f"?min_age=16&first_url=false&season=1&episode=0"
                    )
            # Фильм с одной озвучкой (нет movie-translations-box) или translation_id == "0"
            return None

        return None
    
    def _is_serial(self, iframe_url: str) -> bool:
        return "/serial/" in iframe_url

    def _is_video(self, iframe_url: str) -> bool:
        return "/video/" in iframe_url
    
    def _generate_translations_dict(self, translations_div: Soup) -> dict:
        if not isinstance(translations_div, Soup) and translations_div != None:
            translations = []
            for translation in translations_div:
                a = {}
                a['id'] = translation['value']
                a['type'] = translation['data-translation-type']
                if a['type'] == 'voice':
                    a['type'] = "Озвучка"
                elif a['type'] == 'subtitles':
                    a['type'] = "Субтитры"
                a['name'] = translation.text
                a['series_range'] = self._get_series_range(a['name'])
                translations.append(a)
        else:
            translations = [{"id": "0", "type": "Неизвестно", "name": "Неизвестно", "series_range": (0, 0)}]
        return translations
    
    def _get_series_range(self, translation: str) -> tuple[int, int]:
        if ' эп.)' not in translation:
            return (0, 0)
        s_range = translation[translation.rfind('(') + 1:translation.rfind(' эп.)')].replace('~', '-')
        indx = s_range.find('-')
        try:
            if indx == -1:
                return (1, int(s_range))
            else:
                return (int(s_range[:indx]), int(s_range[indx+1:]))
        except ValueError:
            return (0, 0)

    def _fetch_html(self, url: str) -> str:
        resp = self._get(url)
        if resp.status_code != 200:
            raise errors.ServiceError(f'Произошла ошибка при запросе. Ожидался код "200", получен: "{resp.status_code}"')
        try:
            return resp.text
        except Exception as ex:
            raise errors.ServiceError(f"Произошла ошибка при запросе. Ожидался ответ текстового вида, при попытке получения произошла непредвиденная ошибка: {ex}")

    def _resolve_media_via_search(self, id: str, id_type: str, seria_num: int, translation_id: str) -> tuple[str, str, str] | None:
        if not self._search_fast_path_available:
            return None
        payload = self._build_search_episodes_payload(id, id_type, translation_id)
        if payload is None:
            return None
        ep_cache_key = f"{id}_{id_type}_{translation_id}"
        compact = self._cached_episodes.get(ep_cache_key) if self.use_cache else None
        if compact is None:
            try:
                search_data = self.api_request("search", payload)
            except errors.TokenError:
                self._search_fast_path_available = False
                return None
            except (errors.NoResults, errors.ServiceError):
                return None
            compact = self._build_compact_episode_map(search_data.get("results") or [])
            if compact is None:
                return None
            if self.use_cache:
                self._cached_episodes[ep_cache_key] = compact
        return self._lookup_media_in_compact_map(compact, seria_num)

    def _resolve_direct_media_link(self, video_type: str, video_id: str, video_hash: str, include_skip_segments: bool = False) -> tuple[str, int, dict]:
        urlParams = self._get_cached_url_params()
        used_cached_params = urlParams is not None
        script_url = None
        skip_segments: list[list[int]] = []
        if include_skip_segments or urlParams is None:
            ep_html = self._fetch_html(f"https://{self.player_domain}/{video_type}/{video_id}/{video_hash}/720p")
            self._check_promo_error(ep_html, use_lxml=self.USE_LXML)
            urlParams = self._extract_url_params(ep_html)
            self._cache_url_params(urlParams)
            m_script = _RE_PLAYER_SCRIPT.search(ep_html)
            script_url = m_script.group(1) if m_script else None
            if include_skip_segments:
                skip_segments = self._get_skip_segments(ep_html)
            used_cached_params = False

        try:
            link_data, max_quality, tiles_config = self._get_link_with_data(video_type, video_hash, video_id, urlParams, script_url)
        except errors.ServiceError:
            if not used_cached_params:
                raise
            # Подпись urlParams могла устареть — обновляем 1 раз и повторяем
            self._invalidate_cached_url_params()
            ep_html = self._fetch_html(f"https://{self.player_domain}/{video_type}/{video_id}/{video_hash}/720p")
            self._check_promo_error(ep_html, use_lxml=self.USE_LXML)
            urlParams = self._extract_url_params(ep_html)
            self._cache_url_params(urlParams)
            m_script = _RE_PLAYER_SCRIPT.search(ep_html)
            script_url = m_script.group(1) if m_script else None
            link_data, max_quality, tiles_config = self._get_link_with_data(video_type, video_hash, video_id, urlParams, script_url)

        download_url = str(link_data).replace("https:", "")
        download_url = download_url[: download_url.rfind("/") + 1]
        tiles_config["skip_segments"] = skip_segments
        return download_url, max_quality, tiles_config

    def get_link_from_url(self, url: str, include_skip_segments: bool = False) -> tuple[str, int, dict]:
        """
        Получает ссылку на видеопоток напрямую по ссылке Kodik (/seria/..., /video/... или /serial/...?episode=N),
        например из результатов search() или KodikSearch().with_episodes().
        При include_skip_segments=False для ссылок /seria/ и /video/ работает за 1 HTTP-запрос (при прогретом urlParams).
        """
        if not url or not isinstance(url, str):
            raise ValueError('Для url ожидалась непустая строка')
        norm_url = self.normalize_player_url(url)
        if norm_url.startswith("//"):
            norm_url = "https:" + norm_url
        elif not norm_url.startswith(("http://", "https://")):
            norm_url = f"https://{self.player_domain}/{norm_url.lstrip('/')}"

        if not include_skip_segments:
            m = _RE_DIRECT_MEDIA.search(norm_url)
            if m:
                return self._resolve_direct_media_link(m.group(1), m.group(2), m.group(3))

        data = self._fetch_html(norm_url)
        self._check_promo_error(data, use_lxml=self.USE_LXML)
        urlParams = self._extract_url_params(data)
        self._cache_url_params(urlParams)
        script_url, video_type, video_hash, video_id = self._extract_video_info(data)
        skip_segments = self._get_skip_segments(data) if include_skip_segments else []
        link_data, max_quality, tiles_config = self._get_link_with_data(video_type, video_hash, video_id, urlParams, script_url)
        download_url = str(link_data).replace("https:", "")
        download_url = download_url[: download_url.rfind("/") + 1]
        tiles_config["skip_segments"] = skip_segments
        return download_url, max_quality, tiles_config

    def get_link(self, id: str, id_type: str, seria_num: int, translation_id: str, include_skip_segments: bool = True) -> tuple[str, int, dict]:
        """
        ### Для использования требуется токен kodik
        Возвращает ссылку на видео файл.

        :id: id медиа
        :id_type: тип id (возможные: shikimori, kinopoisk, imdb)
        :seria_num: номер серии (если фильм или одно видео, укажите 0, также 0 корректен если есть нулевой эпизод)
        :translation_id: id перевода (прим: Anilibria = 610, если неизвестно - 0)
        :include_skip_segments: извлекать ли таймкоды пропуска опенинга/эндинга (по умолчанию True).
            При False используется быстрый путь через /search + глобальный urlParams без скачивания HTML плеера.

        Возвращает ссылку в стиле:
        //cloud.solodcdn.com/useruploads/.../.../
        В конце ссылки нужно добавить качество видео: 720.mp4 / 480.mp4 / 360.mp4
        В начале ссылки нужно добавить: http: / https:

        И максимально возможное качество.
        А также массив таймкодов с опенингами и эндингами, если они есть в виде массива массивов.
        Пример: `[[0, 90], [1150, 1300]]`. Где каждый массив это заставка (обычно первый - опенинг, второй - эндинг, но может быть и только один фрагмент), первое число в массиве начало фрагмента в секундах от начала файла, второе число - конец фрагмента в секундах с начала файла.
        """
        # Проверка переданных параметров на правильность типа
        if type(id) == int:
            id = str(id)
        elif type(id) != str:
            raise ValueError(f'Для id ожидался тип str, получен "{type(id)}"')
        if type(seria_num) == str and seria_num.isdigit():
            seria_num = int(seria_num)
        elif type(seria_num) != int:
            raise ValueError(
                f'Для seria_num ожидался тип int, получен "{type(seria_num)}"'
            )
        if type(translation_id) == int:
            translation_id = str(translation_id)
        elif type(translation_id) != str:
            raise ValueError(
                f'Для translation_id ожидался тип str, получен "{type(translation_id)}"'
            )

        # Если уже есть закэшированный embed HTML (например, после get_info) — используем его без лишнего get-player
        default_cache_key = f"{id}_{id_type}_True"
        cached_default_link = self._cached_link_to_info.get(default_cache_key) if self.use_cache else None
        has_cached_embed = bool(cached_default_link and cached_default_link in self._cached_iframe_html)

        # Быстрый путь через /search?with_episodes=true (экономит get-player и 3x более тяжелый /serial/)
        if not has_cached_embed and (not include_skip_segments or self._get_cached_url_params() is not None):
            media = self._resolve_media_via_search(id, id_type, seria_num, translation_id)
            if media is not None:
                return self._resolve_direct_media_link(*media, include_skip_segments=include_skip_segments)

        # Прямой get-player?translationID=... экономит 1 HTTP-запрос (не скачиваем HTML дефолтной озвучки)
        if not has_cached_embed and translation_id != "0" and id_type != "kodik":
            try:
                direct_link = self.get_embed_link(id, id_type, translation_id=translation_id)
            except errors.NoResults:
                direct_link = None
            if direct_link is not None:
                if self._is_serial(direct_link):
                    if seria_num != 0:
                        sep = "&" if "?" in direct_link else "?"
                        target_url = f"{direct_link}{sep}min_age=16&first_url=false&season=1&episode={seria_num}"
                        data = self._fetch_html(target_url)
                    else:
                        data = self._fetch_html(direct_link)
                        if self._has_serial_episode_zero(data):
                            sep = "&" if "?" in direct_link else "?"
                            data = self._fetch_html(f"{direct_link}{sep}min_age=16&first_url=false&season=1&episode=0")
                else:
                    data = self._fetch_html(direct_link)

                self._check_promo_error(data, use_lxml=self.USE_LXML)
                urlParams = self._extract_url_params(data)
                self._cache_url_params(urlParams)
                script_url, video_type, video_hash, video_id = self._extract_video_info(data)
                skip_segments = self._get_skip_segments(data) if include_skip_segments else []
                link_data, max_quality, tiles_config = self._get_link_with_data(video_type, video_hash, video_id, urlParams, script_url)
                download_url = str(link_data).replace("https:", "")
                download_url = download_url[: download_url.rfind("/") + 1]
                tiles_config["skip_segments"] = skip_segments
                return download_url, max_quality, tiles_config

        link = cached_default_link if has_cached_embed else self.get_embed_link(id, id_type)
        
        if self.use_cache and link in self._cached_iframe_html:
            data = self._cached_iframe_html[link]
        else:
            data = self._fetch_html(link)
            if self.use_cache:
                self._cached_iframe_html[link] = data

        soup = Soup(data, "lxml") if self.USE_LXML else Soup(data, "html.parser")
        self._check_promo_error(data, soup, use_lxml=self.USE_LXML)
        urlParams = self._extract_url_params(data)
        self._cache_url_params(urlParams)
        target_url = self._resolve_target_url(link, soup, seria_num, translation_id)
        target_soup = soup
        if target_url is not None:
            data = self._fetch_html(target_url)
            target_soup = None
            self._check_promo_error(data, use_lxml=self.USE_LXML)
            if "urlParams" in data:
                try:
                    urlParams = self._extract_url_params(data)
                    self._cache_url_params(urlParams)
                except Exception:
                    pass
        script_url, video_type, video_hash, video_id = self._extract_video_info(data, target_soup)

        skip_segments = self._get_skip_segments(data) if include_skip_segments else []

        link_data, max_quality, tiles_config = self._get_link_with_data(video_type, video_hash, video_id, urlParams, script_url)

        download_url = str(link_data).replace("https:", "")
        download_url = download_url[: download_url.rfind("/") + 1]
        tiles_config["skip_segments"] = skip_segments
        return download_url, max_quality, tiles_config

    def _extract_video_info(self, html: str, soup: Soup | None = None) -> tuple[str, str, str, str]:
        """
        Извлекает (script_url, video_type, video_hash, video_id) со страницы плеера.
        Сначала через регулярки (быстро и не зависит от порядка тегов <script>),
        при неудаче - старым способом через BeautifulSoup.
        """
        m_script = _RE_PLAYER_SCRIPT.search(html)
        m_type = _RE_VINFO_TYPE.search(html)
        m_hash = _RE_VINFO_HASH.search(html)
        m_id = _RE_VINFO_ID.search(html)
        if m_script and m_type and m_hash and m_id:
            return m_script.group(1), m_type.group(1), m_hash.group(1), m_id.group(1)

        # Fallback: исходная логика (ленивое создание BeautifulSoup)
        if soup is None:
            soup = Soup(html, "lxml") if self.USE_LXML else Soup(html, "html.parser")
        script_url = soup.find_all("script")[1].get_attribute_list("src")[0]
        hash_container = soup.find_all("script")[4].text
        video_type = hash_container[hash_container.find(".type = '") + 9 :]
        video_type = video_type[: video_type.find("'")]
        video_hash = hash_container[hash_container.find(".hash = '") + 9 :]
        video_hash = video_hash[: video_hash.find("'")]
        video_id = hash_container[hash_container.find(".id = '") + 7 :]
        video_id = video_id[: video_id.find("'")]
        return script_url, video_type, video_hash, video_id

    def _get_skip_segments(self, hash_container: str) -> list[list[int]]:
        if "parseSkipButton(" not in hash_container:
            return []

        skip_str = hash_container[hash_container.find("parseSkipButton(\"") + 17:]
        if "\"" in skip_str:
            skip_str = skip_str[: skip_str.find("\"")]
        else:
            skip_str = skip_str[: skip_str.find("'")]

        if not skip_str:
            return []

        segments = []
        for segment in skip_str.split(","):
            if "-" not in segment:
                continue
            try:
                start_str, end_str = segment.split("-")

                start_min, start_sec = start_str.split(":")
                end_min, end_sec = end_str.split(":")

                start_total = int(start_min) * 60 + int(start_sec)
                end_total = int(end_min) * 60 + int(end_sec)

                segments.append([start_total, end_total])
            except (ValueError, IndexError):
                continue

        return segments

    def _parse_ftor_response(self, data: dict) -> tuple[str, int, dict]:
        if 'error' in data and data['error'] == 'Отсутствует или неверный токен':
            raise errors.TokenError('Отсутствует или неверный токен')
        elif 'error' in data:
            raise errors.ServiceError(f"Произошла ошибка при запросе. Ошибка: {data['error']}")

        links = data["links"]
        first_link_list = links.get("360") or next(iter(links.values()))
        data_url = first_link_list[0]["src"]
        url = data_url if "mp4:hls:manifest" in data_url else self._convert(data_url)

        if "/s/m/" in url:
            warnings.warn(PROXY_LINK_WARNING, stacklevel=3)

        max_quality = max(int(x) for x in links.keys())

        tiles_config = {"error": "Tiles not available for this video"}
        if "tiles" in data:
            tiles_data = data["tiles"]
            # Заменяем {index} на %04d чтобы ссылка сразу подходила для большинства плееров (напр. plyr)
            url_pattern = tiles_data.get("pattern", "").replace("{index}", "%04d")
            tiles_config = {
                "url": url_pattern,
                "json": tiles_data
            }

        return url, max_quality, tiles_config

    def _get_link_with_data(self, video_type: str, video_hash: str, video_id: str, urlParams: dict, script_url: str | None = None):
        params = {
            "hash": video_hash,
            "id": video_id,
            "type": video_type,
            'd': urlParams['d'],
            'd_sign': urlParams['d_sign'],
            'pd': urlParams['pd'],
            'pd_sign': urlParams['pd_sign'],
            'ref': urlParams.get('ref', ''),
            'ref_sign': urlParams['ref_sign'],
            'bad_user': 'true',
            'cdn_is_working': 'true',
        }

        headers = {"Content-Type": "application/x-www-form-urlencoded"}

        # Оптимистично используем известный роут ('/ftor') без скачивания JS; при ошибке — fallback на script_url
        post_link = None
        used_optimistic = False
        if script_url:
            if self.use_cache and script_url in self._cached_post_link:
                post_link = self._cached_post_link[script_url]
            elif script_url in KodikParser._shared_post_links:
                post_link = KodikParser._shared_post_links[script_url]
        if not post_link:
            post_link = KodikParser._DEFAULT_POST_LINK
            used_optimistic = True

        resp = self._post(f"https://{self.player_domain}{post_link}", data=params, headers=headers)
        data = None
        if resp.status_code == 200:
            try:
                data = resp.json()
            except Exception:
                data = None

        if data is None and script_url:
            if self.use_cache:
                self._cached_post_link.pop(script_url, None)
            KodikParser._shared_post_links.pop(script_url, None)
            fresh_post_link = self._get_post_link(script_url, force_refresh=True)
            if fresh_post_link != post_link:
                resp = self._post(f"https://{self.player_domain}{fresh_post_link}", data=params, headers=headers)
                try:
                    data = resp.json()
                except Exception as ex:
                    if resp.status_code != 200:
                        raise errors.ServiceError(f'Произошла ошибка при запросе. Ожидался код "200", получен: "{resp.status_code}"')
                    raise errors.ServiceError(f"Произошла ошибка при запросе. Ожидался ответ json, при попытке получения произошла непредвиденная ошибка: {ex}")

        if data is None:
            if resp.status_code != 200:
                raise errors.ServiceError(f'Произошла ошибка при запросе. Ожидался код "200", получен: "{resp.status_code}"')
            try:
                data = resp.json()
            except Exception as ex:
                raise errors.ServiceError(f"Произошла ошибка при запросе. Ожидался ответ json, при попытке получения произошла непредвиденная ошибка: {ex}")

        if used_optimistic and script_url:
            KodikParser._shared_post_links[script_url] = post_link
            if self.use_cache:
                self._cached_post_link[script_url] = post_link

        return self._parse_ftor_response(data)

    def get_m3u8_playlist_link(self, id: str, id_type: str, seria_num: int, translation_id: str, quality: int = 720) -> str:
        """
        Возвращает ссылку на m3u8 плейлист.
        Пример: https://cloud.solodcdn.com/useruploads/.../.../720.mp4:hls:manifest.m3u8

        :id: id медиа
        :id_type: тип id (возможные: shikimori, kinopoisk, imdb)
        :seria_num: номер серии (если фильм или одно видео, укажите 0)
        :translation_id: id перевода (прим: Anilibria = 610, если неизвестно - 0)
        :quality: Желаемое качество (360, 480, 720). Если указанное качество будет больше, чем максимально доступное, вернется ссылка с максимально доступным качеством. По умолчанию: 720
        """
        link_data = self.get_link(id, id_type, seria_num, translation_id, include_skip_segments=False)
        selected_quality = str(min(quality, link_data[1]) if quality in [360, 480, 720] else link_data[1])
        return "https:"+link_data[0]+selected_quality+".mp4:hls:manifest.m3u8"
    
    def get_m3u8_playlist(self, id: str, id_type: str, seria_num: int, translation_id: str, quality: int = 720) -> str:
        """
        Возвращает m3u8 плейлист в виде содержания файла.
        Прим: 
        #EXTM3U
        #EXT-X-TARGETDURATION:6
        #EXT-X-ALLOW-CACHE:YES
        #EXT-X-PLAYLIST-TYPE:VOD
        #EXT-X-VERSION:3
        #EXT-X-MEDIA-SEQUENCE:1
        #EXTINF:6.000,
        https://.../720.mp4:hls:seg-1-v1-a1.ts
        #EXTINF:6.000,
        https://.../720.mp4:hls:seg-2-v1-a1.ts
        #EXTINF:6.000,
        https://.../720.mp4:hls:seg-3-v1-a1.ts

        :id: id медиа
        :id_type: тип id (возможные: shikimori, kinopoisk, imdb)
        :seria_num: номер серии (если фильм или одно видео, укажите 0)
        :translation_id: id перевода (прим: Anilibria = 610, если неизвестно - 0)
        :quality: Желаемое качество (360, 480, 720). Если указанное качество будет больше, чем максимально доступное, вернется содержимое файла с максимально доступным качеством. По умолчанию: 720
        """
        link_data = self.get_link(id, id_type, seria_num, translation_id, include_skip_segments=False)
        selected_quality = str(min(quality, link_data[1]) if quality in [360, 480, 720] else link_data[1])
        
        link = "https:"+link_data[0]+selected_quality+".mp4:hls:manifest.m3u8"
        data = self._get(link)
        if data.status_code == 404:
            raise errors.NoResults(f"Плейлист не найден. Попробуйте сменить качество.")
        elif data.status_code != 200:
            raise errors.ServiceError(f'Произошла ошибка при запросе. Ожидался код "200", получен: "{data.status_code}"')
        try:
            data = data.text
        except Exception as ex:
            raise errors.ServiceError(f"Произошла ошибка при запросе. Ожидался ответ текстового вида, при попытке получения произошла непредвиденная ошибка: {ex}")

        return data.replace('./'+selected_quality+'.mp4', "https:"+link_data[0]+selected_quality+'.mp4')

    def _convert_char(self, char: str, num):
        low = char.islower()
        alph = "ABCDEFGHIJKLMNOPQRSTUVWXYZ"
        if char.upper() in alph:
            ch = alph[(alph.index(char.upper()) + num) % len(alph)]
            if low:
                return ch.lower()
            else:
                return ch
        else:
            return char

    def _convert(self, string: str):
        result, rot = KodikParser._decrypt_link(string, self._crypt_step)
        self._crypt_step = rot
        return result

    def _get_post_link(self, script_url: str, force_refresh: bool = False):
        if not force_refresh:
            if self.use_cache and script_url in self._cached_post_link:
                return self._cached_post_link[script_url]
            if script_url in KodikParser._shared_post_links:
                return KodikParser._shared_post_links[script_url]

        req_url = f"https://{self.player_domain}{script_url}" if not script_url.startswith(("http://", "https://")) else script_url
        req_url = self.normalize_player_url(req_url)
        data = self._get(req_url)
        if data.status_code != 200:
            raise errors.ServiceError(f'Произошла ошибка при запросе. Ожидался код "200", получен: "{data.status_code}"')
        try:
            data = data.text
        except Exception as ex:
            raise errors.ServiceError(f"Произошла ошибка при запросе. Ожидался ответ текстового вида, при попытке получения произошла непредвиденная ошибка: {ex}")

        result = self._parse_post_link_from_js(data)
        KodikParser._DEFAULT_POST_LINK = result
        KodikParser._shared_post_links[script_url] = result
        if self.use_cache:
            self._cached_post_link[script_url] = result
        return result

    @staticmethod
    def get_calendar(self = None, proxy: str | None = None) -> dict:
        """
        Возвращает расписание выхода аниме.
        :self: Необязательно, но можно вызвать эту функцию при инициализированном парсере
        :proxy: прокси для обхода геобана, применяется ко всем запросам к кодику (прим: 'socks5://user:pass@host:port' или 'http://host:port'). Если функция вызывается с указанием self и не указывать proxy дополнительно, то proxy будет использоваться из вызывающего экземпляра парсера.
 
        Возвращает список словарей вида:
        [
            {
            'aired_on': 'YYYY-mm-dd',
            'anime': {'id': 'shikimori id',
                        'image': {'original': 'ссылка на оригинальный постер на шикимори (jpeg)',
                                'preview': 'ссылка на превью постера на шикимори (webp)',
                                'x24': 'ссылка на уменьшенную версию постера на шикимори (webp)',
                                'x48': 'ссылка на уменьшенную версию постера на шикимори (webp)',
                                'x96': 'ссылка на уменьшенную версию постера на шикимори (webp)'},
                        'name': 'Оригинальное название',
                        'russian': 'Русское название'},
            'duration': 0,
            'episodes': 8,
            'episodes_aired': 0,
            'kind': 'тип аниме (movie, tv, ...)',
            'next_episode': 1,
            'next_episode_at': 'YYYY-mm-ddTHH:MM:SSZ',
            'released_on': 'YYYY-mm-dd',
            'score': 0.0,
            'status': 'статус (anons, ongoing)'
            },
            ...
        ]
        """
        if not(proxy is None) or self is None:
            proxies = {"http": proxy, "https": proxy} if proxy else None
        else:
            proxies = self.proxies
        http = self.session if isinstance(self, KodikParser) else requests
        data = http.get(f'https://dumps.kodikres.com/calendar.json', proxies=proxies)
        try:
            data = data.json()
        except Exception as ex:
            if data.status_code != 200:
                raise errors.ServiceError(f'Произошла ошибка при запросе. Ожидался код "200", получен: "{data.status_code}"')
            raise errors.ServiceError(f"Произошла ошибка при запросе. Ожидался ответ json, при попытке получения произошла непредвиденная ошибка: {ex}")
        return data

    @staticmethod
    def get_token(proxy: str | None = None) -> str:
        """
        ! ВНИМАНИЕ ! Данная функция делает запрос на оф. репозиторий библиотеки для получения списка токенов.
        После этого происходит поиск рабочих токенов методом перебора, это займет некоторое время, так как частота запросов ограничена 
        для предотвращения превышения лимита по запросам.
        Рекомендуется после первого применения функции записать полученный токен и при инициализации класса передавать токен
        """
        def decrypt_token(tkn: str) -> str:
            p1 = tkn[:len(tkn)//2][::-1]
            p2 = tkn[len(tkn)//2:][::-1]
            p1 = b64decode(p1.encode('utf-8'))
            p1 = p1.decode('utf-8')
            p2 = b64decode(p2.encode('utf-8'))
            p2 = p2.decode('utf-8')
            return p2+p1

        from time import sleep
        data = requests.get("https://raw.githubusercontent.com/YaNesyTortiK/AnimeParsers/refs/heads/main/kdk_tokns/tokens.json")
        __gh_tokens = json.loads(data.text)

        _tmp_parser = KodikParser(token="", validate_token=False)

        # Проверка stable
        for token in __gh_tokens['stable']:
            _tmp_parser.TOKEN = decrypt_token(token["tokn"])
            try:
                if _tmp_parser.validate_token(print_info=False):
                    return _tmp_parser.TOKEN
            except errors.TokenError:
                pass
            sleep(2) # Задержка между проверками
        
        # Проверка unstable
        for token in __gh_tokens['unstable']:
            _tmp_parser.TOKEN = decrypt_token(token["tokn"])
            try:
                if _tmp_parser.validate_token(print_info=False):
                    return _tmp_parser.TOKEN
            except errors.TokenError:
                pass
            sleep(2) # Задержка между проверками

        # legacy проверять не имеет смысла, т.к. там все равно не пройдет валидация
        if len(__gh_tokens['legacy']) == 0:
            # Получение токена который не работает для поиска и списков
            try:
                script_url = 'https://kodik-add.com/add-players.min.js?v=2'
                data = requests.get(script_url).text
            except requests.exceptions.SSLError:
                # Если проблема с сертификатом
                script_url = 'http://kodik-add.com/add-players.min.js?v=2'
                data = requests.get(script_url, verify=False).text
            except:
                raise errors.TokenError("Произошла ошибка при получении токена от кодика. Не найдено ни одного рабочего токена!")
            token = data[data.find('token=')+7:]
            token = token[:token.find('"')]
            print("[KodikParser] No fully working tokens were found! Using legacy token with restrictions to api functions!")
            return token
        else:
            print("[KodikParser] No fully working tokens were found! Using legacy token with restrictions to api functions!")
            return decrypt_token(__gh_tokens['legacy'][0]["tokn"])
    
    def validate_token(self, print_info: bool = True) -> bool:
        """
        Проверяет доступность функций парсера с текущим токеном.
        Используются только легковесные запросы к API (без загрузки страниц и скриптов плеера):
        - search: base_search, base_search_by_id
        - list: get_list
        - get-player: get_embed_link (от него зависят get_info, get_link, get_m3u8_playlist и т.д.,
          остальные запросы этих функций токен не используют)
        """
        if self.TOKEN:
            res = True
            checks = [
                (("base_search",), lambda: self.base_search("Кулинарные скитания", limit=1, include_material_data=False)),
                (("base_search_by_id",), lambda: self.base_search_by_id("53446", "shikimori", limit=1, include_material_data=False)),
                (("get_info", "get_link"), lambda: self.get_embed_link("53446", "shikimori")),
                (("get_list",), lambda: self.get_list(limit_per_page=1, pages_to_parse=1, include_material_data=False)),
            ]
            for func_names, check in checks:
                try:
                    check()
                except errors.TokenError:
                    if print_info:
                        for name in func_names:
                            print(f"[Token validation] Токен неверен для функции {name}")
                    res = False
                except Exception as ex:
                    raise errors.UnexpectedBehavior(f"[Token validation] Произошла непредвиденная ошибка при валидации токена: {ex}")
            return res
        else:
            raise errors.TokenError(f"Для валидации токена он должен быть указан при инициализации или получен автоматически. Текущий токен: {self.TOKEN}")
