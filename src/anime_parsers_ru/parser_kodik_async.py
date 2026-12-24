import requests
try:
    import lxml
except ImportError:
    LXML_WORKS = False
else:
    LXML_WORKS = True
import asyncio
import json
import warnings
from bs4 import BeautifulSoup as Soup
from base64 import b64decode

try:
    import aiohttp
    from aiohttp_socks import ProxyConnector
except ImportError:
    ASYNC_WORKS = False
else:
    ASYNC_WORKS = True

try:
    from . import errors # Импорт если библиотека установлена
    from .internal_tools import AsyncSession, TTLCache, KodikDomainManager
    from .parser_kodik import KodikParser, PROXY_LINK_WARNING, _RE_DIRECT_MEDIA, _RE_PLAYER_SCRIPT
except ImportError:
    import errors # Импорт если библиотека не установлена и файл лежит локально
    from internal_tools import AsyncSession, TTLCache, KodikDomainManager
    from parser_kodik import KodikParser, PROXY_LINK_WARNING, _RE_DIRECT_MEDIA, _RE_PLAYER_SCRIPT

class KodikParserAsync:
    """
    Асинхронный парсер для плеера Kodik
    """
    def __init__(self, token: str|None = None, use_lxml: bool = False, validate_token: bool = False, proxy: str|None = None, use_cache: bool = False, cache_ttl: int = 3600, cache_maxsize: int = 100, timeout: float = 15.0) -> None:
        """
        :token: токен kodik для поиска по его базе. Если не указан будет произведена попытка автоматического получения токена
        :use_lxml: использовать lxml парсер (в некоторых случаях lxml может не работать)
        :validate_token: валидация токена (по умолчанию False). Для валидации токена воспользуйтесь функцией validate_token
        :proxy: прокси для обхода геобана (прим: 'socks5://user:pass@host:port' или 'http://host:port')
        :use_cache: кеширование результатов запросов (LRU + TTL)
        :cache_ttl: время жизни элемента в кэше в секундах (по умолчанию 3600)
        :cache_maxsize: максимальный размер кэша (по умолчанию 100)
        :timeout: таймаут HTTP-запросов в секундах (по умолчанию 15.0)
        """
        if not ASYNC_WORKS:
            raise ImportError("Для использования данного класса требуется установка библиотек aiohttp и aiohttp-socks.")
        if token is None:
            token = KodikParserAsync.get_token_sync() # Попытка получения токена автоматически
        self.TOKEN = token
        self.proxy = proxy
        self.timeout = timeout
        self.use_cache = use_cache
        if not LXML_WORKS and use_lxml:
            raise ImportWarning('Параметр use_lxml установлен в true, однако при попытке импорта lxml произошла ошибка')
        self.USE_LXML = use_lxml
        self.requests = AsyncSession(proxy=proxy, timeout=timeout)
        self.domain_manager = KodikDomainManager()
        self._crypt_step = None
        self._search_fast_path_available = True
        self._cached_post_link = TTLCache(maxsize=cache_maxsize, ttl=cache_ttl) if use_cache else {}
        self._cached_link_to_info = TTLCache(maxsize=cache_maxsize, ttl=cache_ttl) if use_cache else {}
        self._cached_iframe_html = TTLCache(maxsize=cache_maxsize, ttl=cache_ttl) if use_cache else {}
        self._cached_episodes = TTLCache(maxsize=cache_maxsize, ttl=cache_ttl) if use_cache else {}
        if validate_token:
            print("\n[KodikParserAsync] Внимание! Для автоматической валидации токена используйте синхронный вариант данного класса! "\
                  "Или вызовите функцию `await validate_token()` отдельно.")

    async def close(self) -> None:
        """Закрывает асинхронную HTTP-сессию"""
        await self.requests.close()

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        await self.close()

    async def api_request(self, endpoint: str, filters: dict = {}, parameters: dict = {}) -> dict:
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
        data = await self.requests.post(url, data=payload)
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

    async def base_search(self, title: str, limit: int = 50, include_material_data: bool = True, anime_status: str|None = None, strict: bool = False) -> dict:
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
            data = await self.api_request(
                'search',
                payload
            )
        except errors.NoResults:
            raise errors.NoResults(f'По запросу "{title}" ничего не найдено')
        return data
    
    async def base_search_by_id(self, id: str, id_type: str, limit: int = 50, include_material_data: bool = True) -> dict:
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
            data = await self.api_request(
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
    
    async def get_list(self, limit_per_page: int = 50, pages_to_parse: int = 1, include_material_data: bool = True, anime_status: str|None = None, only_anime: bool = False, start_from: str|None = None) -> tuple[list[dict],str]:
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
            ...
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
                data = await self.api_request(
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

    async def search(self, title: str, limit: int|None = None, include_material_data: bool = True, anime_status: str|None = None, strict: bool = False, only_anime: bool = False) -> list:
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
            search_data = await self.base_search(title, include_material_data=include_material_data, anime_status=anime_status, strict=strict)
        else:
            search_data = await self.base_search(title, limit, include_material_data=include_material_data, anime_status=anime_status, strict=strict)
        return self._prettify_data(search_data['results'], only_anime=only_anime)
    
    async def search_by_id(self, id: str, id_type: str, limit: int|None = None) -> list:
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
            search_data = await self.base_search_by_id(id, id_type, include_material_data=True)
        else:
            search_data = await self.base_search_by_id(id, id_type, limit, include_material_data=True)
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
    
    async def translations(self, id: str, id_type: str) -> list:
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
        data = await self.get_info(id, id_type)
        return data['translations']
    
    async def series_count(self, id: str, id_type: str) -> int:
        """
        ### Для использования требуется токен kodik
        Возвращает количество серий для медиафайла по id.

        :id: id медиа
        :id_type: тип id (возможные: shikimori, kinopoisk, imdb, mdl, kodik, worldart_animation, worldart_cinema) (Для кодика нужно указывать в формате: serial-1234 / movie-1234)
        """
        data = await self.get_info(id, id_type)
        return data['series_count']

    async def get_embed_link(self, id: str, id_type: str, https: bool = True, translation_id: str | None = None) -> str:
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

        serv = KodikParser._build_get_player_url(self.TOKEN, id, id_type, tr_key)
        data = await self.requests.get(serv)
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
    
    async def get_info(self, id: str, id_type: str) -> dict:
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

        link = await self.get_embed_link(id, id_type)
        return await self.get_info_from_embed(link)

    async def get_info_from_embed(self, embed_link: str) -> dict:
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
            resp = await self.requests.get(embed_link)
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
                    KodikParser._cache_url_params(self, KodikParser._extract_url_params(data))
                except Exception:
                    pass

        soup = Soup(data, 'lxml') if self.USE_LXML else Soup(data, 'html.parser')
        KodikParser._check_promo_error(data, soup, use_lxml=self.USE_LXML)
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
    
    def _is_serial(self, iframe_url: str) -> bool:
        return "/serial/" in iframe_url

    def _is_video(self, iframe_url: str) -> bool:
        return "/video/" in iframe_url
    
    def _generate_translations_dict(self, translations_div: Soup | None) -> dict:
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



    async def _fetch_html(self, url: str) -> str:
        resp = await self.requests.get(url)
        if resp.status_code != 200:
            raise errors.ServiceError(f'Произошла ошибка при запросе. Ожидался код "200", получен: "{resp.status_code}"')
        try:
            return resp.text
        except Exception as ex:
            raise errors.ServiceError(f"Произошла ошибка при запросе. Ожидался ответ текстового вида, при попытке получения произошла непредвиденная ошибка: {ex}")

    async def warmup_url_params(self, sample_url: str | None = None, sample_id: str = "53446", sample_id_type: str = "shikimori", force: bool = False) -> bool:
        """
        Прогревает глобальный кэш urlParams (и TLS keep-alive к player_domain),
        чтобы первый запрос после старта сразу шёл за 1 RTT без лишнего последовательного GET.
        """
        if not force and KodikParser._get_cached_url_params(self) is not None:
            return True
        try:
            if sample_url:
                target_url = self.normalize_player_url(sample_url)
                if target_url.startswith("//"):
                    target_url = "https:" + target_url
            else:
                target_url = await self.get_embed_link(sample_id, sample_id_type)
            html = await self._fetch_html(target_url)
            KodikParser._check_promo_error(html, use_lxml=self.USE_LXML)
            if "urlParams" not in html:
                return False
            params = KodikParser._extract_url_params(html)
            KodikParser._cache_url_params(self, params)
            return KodikParser._get_cached_url_params(self) is not None
        except Exception:
            return False

    async def _resolve_media_via_search(self, id: str, id_type: str, seria_num: int, translation_id: str) -> tuple[str, str, str] | None:
        if not self._search_fast_path_available:
            return None
        payload = KodikParser._build_search_episodes_payload(id, id_type, translation_id)
        if payload is None:
            return None
        ep_cache_key = f"{id}_{id_type}_{translation_id}"
        compact = self._cached_episodes.get(ep_cache_key) if self.use_cache else None
        if compact is None:
            try:
                search_data = await self.api_request("search", payload)
            except errors.TokenError:
                self._search_fast_path_available = False
                return None
            except (errors.NoResults, errors.ServiceError):
                return None
            compact = KodikParser._build_compact_episode_map(search_data.get("results") or [])
            if compact is None:
                return None
            if self.use_cache:
                self._cached_episodes[ep_cache_key] = compact
        return KodikParser._lookup_media_in_compact_map(compact, seria_num)

    async def _resolve_direct_media_link(self, video_type: str, video_id: str, video_hash: str, include_skip_segments: bool = False, skip_segments_timeout: float = 2.0) -> tuple[str, int, dict]:
        direct_url = f"https://{self.player_domain}/{video_type}/{video_id}/{video_hash}/720p"
        urlParams = KodikParser._get_cached_url_params(self)
        used_cached_params = urlParams is not None
        script_url = None
        skip_segments: list[list[int]] = []

        if include_skip_segments and urlParams is not None:
            # Параллельно забираем легкий HTML (/seria/, ~21КБ) ради skip_segments и POST /ftor за 1 RTT!
            # HTML обрабатывается как best-effort: если POST /ftor уже отдал рабочую ссылку, сбой или
            # подвисание /seria/ не роняет получение видео (ограничиваем ожидание skip_segments_timeout).
            html_task = asyncio.create_task(self._fetch_html(direct_url))
            ftor_task = asyncio.create_task(self._get_link_with_data(video_type, video_hash, video_id, urlParams, None))
            html_res: str | Exception | None = None
            ftor_res: tuple | Exception | None = None
            try:
                done, _ = await asyncio.wait((html_task, ftor_task), return_when=asyncio.FIRST_COMPLETED)
                if ftor_task in done:
                    try:
                        ftor_res = ftor_task.result()
                    except Exception as exc:
                        ftor_res = exc
                    if not isinstance(ftor_res, Exception):
                        if not html_task.done():
                            try:
                                html_res = await asyncio.wait_for(asyncio.shield(html_task), timeout=skip_segments_timeout)
                            except asyncio.TimeoutError:
                                html_task.cancel()
                                try:
                                    await html_task
                                except (asyncio.CancelledError, Exception):
                                    pass
                                html_res = None
                            except Exception as exc:
                                html_res = exc
                        else:
                            try:
                                html_res = html_task.result()
                            except Exception as exc:
                                html_res = exc
                    else:
                        try:
                            html_res = await html_task
                        except Exception as exc:
                            html_res = exc
                else:
                    try:
                        html_res = html_task.result()
                    except Exception as exc:
                        html_res = exc
                    try:
                        ftor_res = await ftor_task
                    except Exception as exc:
                        ftor_res = exc
            except BaseException:
                for pending in (html_task, ftor_task):
                    if not pending.done():
                        pending.cancel()
                await asyncio.gather(html_task, ftor_task, return_exceptions=True)
                raise

            fresh_params = None
            if isinstance(html_res, str):
                skip_segments = self._get_skip_segments(html_res)
                if "urlParams" in html_res:
                    try:
                        fresh_params = KodikParser._extract_url_params(html_res)
                        KodikParser._cache_url_params(self, fresh_params)
                    except Exception:
                        pass

            if isinstance(ftor_res, Exception):
                if isinstance(html_res, str):
                    KodikParser._check_promo_error(html_res, use_lxml=self.USE_LXML)
                if isinstance(ftor_res, errors.ServiceError) and fresh_params is not None:
                    m_script = _RE_PLAYER_SCRIPT.search(html_res)
                    script_url = m_script.group(1) if m_script else None
                    link_data, max_quality, tiles_config = await self._get_link_with_data(
                        video_type, video_hash, video_id, fresh_params, script_url
                    )
                else:
                    raise ftor_res
            else:
                link_data, max_quality, tiles_config = ftor_res
        else:
            if urlParams is None:
                ep_html = await self._fetch_html(direct_url)
                KodikParser._check_promo_error(ep_html, use_lxml=self.USE_LXML)
                urlParams = KodikParser._extract_url_params(ep_html)
                KodikParser._cache_url_params(self, urlParams)
                m_script = _RE_PLAYER_SCRIPT.search(ep_html)
                script_url = m_script.group(1) if m_script else None
                if include_skip_segments:
                    skip_segments = self._get_skip_segments(ep_html)
            try:
                link_data, max_quality, tiles_config = await self._get_link_with_data(video_type, video_hash, video_id, urlParams, script_url)
            except errors.ServiceError:
                if not used_cached_params:
                    raise
                KodikParser._invalidate_cached_url_params(self)
                ep_html = await self._fetch_html(direct_url)
                KodikParser._check_promo_error(ep_html, use_lxml=self.USE_LXML)
                urlParams = KodikParser._extract_url_params(ep_html)
                KodikParser._cache_url_params(self, urlParams)
                m_script = _RE_PLAYER_SCRIPT.search(ep_html)
                script_url = m_script.group(1) if m_script else None
                if include_skip_segments:
                    skip_segments = self._get_skip_segments(ep_html)
                link_data, max_quality, tiles_config = await self._get_link_with_data(video_type, video_hash, video_id, urlParams, script_url)

        download_url = str(link_data).replace("https:", "")
        download_url = download_url[: download_url.rfind("/") + 1]
        tiles_config["skip_segments"] = skip_segments
        return download_url, max_quality, tiles_config

    async def get_link_from_url(self, url: str, include_skip_segments: bool = False) -> tuple[str, int, dict]:
        """
        Асинхронно получает ссылку на видеопоток напрямую по ссылке Kodik (/seria/..., /video/... или /serial/...?episode=N),
        например из результатов search() или KodikSearch().with_episodes().
        Для ссылок /seria/ и /video/ при прогретом urlParams работает за 1 RTT (даже с include_skip_segments=True — запросы идут параллельно).
        """
        if not url or not isinstance(url, str):
            raise ValueError('Для url ожидалась непустая строка')
        norm_url = self.normalize_player_url(url)
        if norm_url.startswith("//"):
            norm_url = "https:" + norm_url
        elif not norm_url.startswith(("http://", "https://")):
            norm_url = f"https://{self.player_domain}/{norm_url.lstrip('/')}"

        m = _RE_DIRECT_MEDIA.search(norm_url)
        if m:
            return await self._resolve_direct_media_link(m.group(1), m.group(2), m.group(3), include_skip_segments=include_skip_segments)

        data = await self._fetch_html(norm_url)
        KodikParser._check_promo_error(data, use_lxml=self.USE_LXML)
        urlParams = KodikParser._extract_url_params(data)
        KodikParser._cache_url_params(self, urlParams)
        script_url, video_type, video_hash, video_id = self._extract_video_info(data)
        skip_segments = self._get_skip_segments(data) if include_skip_segments else []
        link_data, max_quality, tiles_config = await self._get_link_with_data(video_type, video_hash, video_id, urlParams, script_url)
        download_url = str(link_data).replace("https:", "")
        download_url = download_url[: download_url.rfind("/") + 1]
        tiles_config["skip_segments"] = skip_segments
        return download_url, max_quality, tiles_config

    async def get_link(self, id: str, id_type: str, seria_num: int, translation_id: str, include_skip_segments: bool = True) -> tuple[str, int, dict]:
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
        //cloud.solodcdn.com/useruploads/<uuid>/<hash>:<ts>/
        В конце ссылки нужно добавить качество: 720.mp4 / 480.mp4 / 360.mp4
        В начале добавить: http: / https:

        А также массив таймкодов с опенингами и эндингами, если они есть в виде массива массивов.
        Пример: `[[0, 90], [1150, 1300]]`. Где каждый массив это заставка (обычно первый - опенинг, второй - эндинг, но может быть и только один фрагмент), первое число в массиве начало фрагмента в секундах от начала файла, второе число - конец фрагмента в секундах с начала файла.

        """
        if type(id) == int:
            id = str(id)
        elif type(id) != str:
            raise ValueError(f'Для id ожидался тип str, получен "{type(id)}"')
        if type(seria_num) == str and seria_num.isdigit():
            seria_num = int(seria_num)
        elif type(seria_num) != int:
            raise ValueError(f'Для seria_num ожидался тип int, получен "{type(seria_num)}"')
        if type(translation_id) == int:
            translation_id = str(translation_id)
        elif type(translation_id) != str:
            raise ValueError(f'Для translation_id ожидался тип str, получен "{type(translation_id)}"')

        # Если уже есть закэшированный embed HTML (например, после get_info) — используем его без лишнего get-player
        default_cache_key = f"{id}_{id_type}_True"
        cached_default_link = self._cached_link_to_info.get(default_cache_key) if self.use_cache else None
        has_cached_embed = bool(cached_default_link and cached_default_link in self._cached_iframe_html)

        # Быстрый путь через /search?with_episodes=true (при include_skip_segments=False — 0 HTML;
        # при include_skip_segments=True и прогретом urlParams — параллельный GET /seria/ + POST /ftor за 1 RTT!)
        if not has_cached_embed and (not include_skip_segments or KodikParser._get_cached_url_params(self) is not None):
            media = await self._resolve_media_via_search(id, id_type, seria_num, translation_id)
            if media is not None:
                return await self._resolve_direct_media_link(*media, include_skip_segments=include_skip_segments)

        # Прямой get-player?translationID=... экономит 1 HTTP-запрос (не скачиваем HTML дефолтной озвучки)
        if not has_cached_embed and translation_id != "0" and id_type != "kodik":
            try:
                direct_link = await self.get_embed_link(id, id_type, translation_id=translation_id)
            except errors.NoResults:
                direct_link = None
            if direct_link is not None:
                if self._is_serial(direct_link):
                    if seria_num != 0:
                        sep = "&" if "?" in direct_link else "?"
                        target_url = f"{direct_link}{sep}min_age=16&first_url=false&season=1&episode={seria_num}"
                        data = await self._fetch_html(target_url)
                    else:
                        data = await self._fetch_html(direct_link)
                        if KodikParser._has_serial_episode_zero(data):
                            sep = "&" if "?" in direct_link else "?"
                            data = await self._fetch_html(f"{direct_link}{sep}min_age=16&first_url=false&season=1&episode=0")
                else:
                    data = await self._fetch_html(direct_link)

                KodikParser._check_promo_error(data, use_lxml=self.USE_LXML)
                urlParams = KodikParser._extract_url_params(data)
                KodikParser._cache_url_params(self, urlParams)
                script_url, video_type, video_hash, video_id = self._extract_video_info(data)
                skip_segments = self._get_skip_segments(data) if include_skip_segments else []
                link_data, max_quality, tiles_config = await self._get_link_with_data(video_type, video_hash, video_id, urlParams, script_url)
                download_url = str(link_data).replace("https:", "")
                download_url = download_url[: download_url.rfind("/") + 1]
                tiles_config["skip_segments"] = skip_segments
                return download_url, max_quality, tiles_config

        link = cached_default_link if has_cached_embed else await self.get_embed_link(id, id_type)

        if self.use_cache and link in self._cached_iframe_html:
            data = self._cached_iframe_html[link]
        else:
            data = await self._fetch_html(link)
            if self.use_cache:
                self._cached_iframe_html[link] = data
        
        soup = Soup(data, 'lxml') if self.USE_LXML else Soup(data, 'html.parser')
        KodikParser._check_promo_error(data, soup, use_lxml=self.USE_LXML)
        urlParams = KodikParser._extract_url_params(data)
        KodikParser._cache_url_params(self, urlParams)
        target_url = KodikParser._resolve_target_url(self, link, soup, seria_num, translation_id)
        target_soup = soup
        if target_url is not None:
            data = await self._fetch_html(target_url)
            target_soup = None
            KodikParser._check_promo_error(data, use_lxml=self.USE_LXML)
            if "urlParams" in data:
                try:
                    urlParams = KodikParser._extract_url_params(data)
                    KodikParser._cache_url_params(self, urlParams)
                except Exception:
                    pass
        script_url, video_type, video_hash, video_id = self._extract_video_info(data, target_soup)

        skip_segments = self._get_skip_segments(data) if include_skip_segments else []

        link_data, max_quality, tiles_config = await self._get_link_with_data(video_type, video_hash, video_id, urlParams, script_url)

        download_url = str(link_data).replace("https:", "")
        download_url = download_url[: download_url.rfind("/") + 1]
        tiles_config["skip_segments"] = skip_segments
        return download_url, max_quality, tiles_config

    def _extract_video_info(self, html: str, soup: Soup | None = None) -> tuple[str, str, str, str]:
        """
        Извлекает (script_url, video_type, video_hash, video_id) со страницы плеера.
        Логика общая с синхронным парсером: регулярки + fallback на BeautifulSoup.
        """
        return KodikParser._extract_video_info(self, html, soup)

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
    async def _get_link_with_data(self, video_type: str, video_hash: str, video_id: str, urlParams: dict, script_url: str | None = None):
        params={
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

        headers = {
            "Content-Type": "application/x-www-form-urlencoded"
        }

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

        resp = await self.requests.post(f'https://{self.player_domain}{post_link}', data=params, headers=headers)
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
            fresh_post_link = await self._get_post_link(script_url, force_refresh=True)
            if fresh_post_link != post_link:
                resp = await self.requests.post(f'https://{self.player_domain}{fresh_post_link}', data=params, headers=headers)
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

        return KodikParser._parse_ftor_response(self, data)

    async def get_m3u8_playlist_link(self, id: str, id_type: str, seria_num: int, translation_id: str, quality: int = 720) -> str:
        """
        Возвращает ссылку на m3u8 плейлист.
        Пример: https://cloud.solodcdn.com/useruploads/.../.../720.mp4:hls:manifest.m3u8

        :id: id медиа
        :id_type: тип id (возможные: shikimori, kinopoisk, imdb)
        :seria_num: номер серии (если фильм или одно видео, укажите 0)
        :translation_id: id перевода (прим: Anilibria = 610, если неизвестно - 0)
        :quality: Желаемое качество (360, 480, 720). Если указанное качество будет больше, чем максимально доступное, вернется ссылка с максимально доступным качеством. По умолчанию: 720
        """
        link_data = await self.get_link(id, id_type, seria_num, translation_id, include_skip_segments=False)
        selected_quality = str(min(quality, link_data[1]) if quality in [360, 480, 720] else link_data[1])
        return "https:"+link_data[0]+selected_quality+".mp4:hls:manifest.m3u8"
    
    async def get_m3u8_playlist(self, id: str, id_type: str, seria_num: int, translation_id: str, quality: int = 720) -> str:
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
        link_data = await self.get_link(id, id_type, seria_num, translation_id, include_skip_segments=False)
        selected_quality = str(min(quality, link_data[1]) if quality in [360, 480, 720] else link_data[1])
        
        link = "https:"+link_data[0]+selected_quality+".mp4:hls:manifest.m3u8"
        data = await self.requests.get(link)
        if data.status_code == 404:
            raise errors.NoResults("Плейлист не найден. Попробуйте сменить качество.")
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

    async def _get_post_link(self, script_url: str, force_refresh: bool = False):
        if not force_refresh:
            if self.use_cache and script_url in self._cached_post_link:
                return self._cached_post_link[script_url]
            if script_url in KodikParser._shared_post_links:
                return KodikParser._shared_post_links[script_url]

        req_url = f'https://{self.player_domain}{script_url}' if not script_url.startswith(("http://", "https://")) else script_url
        req_url = self.normalize_player_url(req_url)
        data = await self.requests.get(req_url)
        if data.status_code != 200:
            raise errors.ServiceError(f'Произошла ошибка при запросе. Ожидался код "200", получен: "{data.status_code}"')
        try:
            data = data.text
        except Exception as ex:
            raise errors.ServiceError(f"Произошла ошибка при запросе. Ожидался ответ текстового вида, при попытке получения произошла непредвиденная ошибка: {ex}")

        result = KodikParser._parse_post_link_from_js(data)
        KodikParser._DEFAULT_POST_LINK = result
        KodikParser._shared_post_links[script_url] = result
        if self.use_cache:
            self._cached_post_link[script_url] = result
        return result
    
    async def get_calendar(self) -> dict:
        """
        Возвращает расписание выхода аниме.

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
        data = await self.requests.get(f'https://dumps.kodikres.com/calendar.json')
        try:
            data = data.json()
        except Exception as ex:
            if data.status_code != 200:
                raise errors.ServiceError(f'Произошла ошибка при запросе. Ожидался код "200", получен: "{data.status_code}"')
            raise errors.ServiceError(f"Произошла ошибка при запросе. Ожидался ответ json, при попытке получения произошла непредвиденная ошибка: {ex}")
        return data

    @staticmethod
    async def get_token() -> str:
        """
        ! ВНИМАНИЕ ! Данная функция делает запрос на оф. репозиторий библиотеки для получения списка токенов.
        После этого происходит поиск рабочих токенов методом перебора, это займет некоторое время, так как частота запросов ограничена 
        для предотвращения превышения лимита по запросам.
        Рекомендуется после первого применения функции записать полученный токен и при инициализации класса передавать токен
        """
        req = AsyncSession()

        def decrypt_token(tkn: str) -> str:
            p1 = tkn[:len(tkn)//2][::-1]
            p2 = tkn[len(tkn)//2:][::-1]
            p1 = b64decode(p1.encode('utf-8'))
            p1 = p1.decode('utf-8')
            p2 = b64decode(p2.encode('utf-8'))
            p2 = p2.decode('utf-8')
            return p2+p1

        _tmp_parser = KodikParserAsync(token="", validate_token=False)
        try:
            data = await req.get("https://raw.githubusercontent.com/YaNesyTortiK/AnimeParsers/refs/heads/main/kdk_tokns/tokens.json")
            __gh_tokens = json.loads(data.text)

            # Проверка stable
            for token in __gh_tokens['stable']:
                _tmp_parser.TOKEN = decrypt_token(token["tokn"])
                try:
                    if await _tmp_parser.validate_token(print_info=False):
                        return _tmp_parser.TOKEN
                except errors.TokenError:
                    pass
                await req.sleep(2)
            
            # Проверка unstable
            for token in __gh_tokens['unstable']:
                _tmp_parser.TOKEN = decrypt_token(token["tokn"])
                try:
                    if await _tmp_parser.validate_token(print_info=False):
                        return _tmp_parser.TOKEN
                except errors.TokenError:
                    pass
                await req.sleep(2) # Задержка между проверками

            # legacy проверять не имеет смысла, т.к. там все равно не пройдет валидация
            if len(__gh_tokens['legacy']) == 0:
                
                # Получение токена который не работает для поиска и списков
                try:
                    script_url = 'https://kodik-add.com/add-players.min.js?v=2'
                    data = (await req.get(script_url)).text
                except Exception as ex:
                    raise errors.ServiceError(f"\n\n!!! Невозможно получить токен из файлов кодика. Возможно проблема в сертификатах сервера. Воспользуйтесь синхронным вариантом функции.\nException: {ex}")
                token = data[data.find('token=')+7:]
                token = token[:token.find('"')]
                print("[KodikParser] No fully working tokens were found! Using legacy token with restrictions to api functions!")
                return token
            else:
                print("[KodikParser] No fully working tokens were found! Using legacy token with restrictions to api functions!")
                return decrypt_token(__gh_tokens['legacy'][0]["tokn"])
        finally:
            await req.close()
            await _tmp_parser.close()

    @staticmethod
    def get_token_sync() -> str:
        """
        ! ВНИМАНИЕ ! Данная функция делает запрос на оф. репозиторий библиотеки для получения списка токенов.
        После этого происходит поиск рабочих токенов методом перебора, это займет некоторое время, так как частота запросов ограничена 
        для предотвращения превышения лимита по запросам.
        Рекомендуется после первого применения функции записать полученный токен и при инициализации класса передавать токен
        """
        return KodikParser.get_token()
    
    
    async def validate_token(self, print_info: bool = True) -> bool:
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
            results = await asyncio.gather(*(check() for _, check in checks), return_exceptions=True)
            for (func_names, _), outcome in zip(checks, results):
                if isinstance(outcome, errors.TokenError):
                    if print_info:
                        for name in func_names:
                            print(f"[Token validation] Токен неверен для функции {name}")
                    res = False
                elif isinstance(outcome, Exception):
                    raise errors.UnexpectedBehavior(f"[Token validation] Произошла непредвиденная ошибка при валидации токена: {outcome}")
            return res
        else:
            raise errors.TokenError(f"Для валидации токена он должен быть указан при инициализации или получен автоматически. Текущий токен: {self.TOKEN}")

    @property
    def player_domain(self) -> str:
        """Текущий активный домен плеера (например, 'kodikplayer.com')"""
        return self.domain_manager.get_player_domain()

    def normalize_player_url(self, url: str) -> str:
        """Нормализует URL, заменяя любые устаревшие зеркала кодика на актуальный домен"""
        return self.domain_manager.normalize_url(url)

    async def update_player_domains(self) -> bool:
        """Асинхронно обновляет список актуальных зеркал Kodik"""
        return await self.domain_manager.update_async(self.requests)
