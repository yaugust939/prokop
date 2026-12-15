"""Веб-контур PROKOP (0.17.0): поиск в интернете и чтение страниц.

Поиск — HTTP-провайдеры (`ddg`, `searxng`, `mojeek`, `brave`, `serpapi`) или
явный браузерный провайдер `browser` (Bing/Chromium через Playwright, optional
extra `browser`, ленивый импорт). Чтение — HTTP (`fetch_http`) или JS-рендер
браузером по режиму `web.fetch_render: off|fallback|always`.

Пакет намеренно не импортирует подмодули при импорте пакета (и тем более
`playwright`): конфигурация, SSRF-защита, очистка HTML, HTTP- и
браузерный провайдеры подключаются явно.
"""
