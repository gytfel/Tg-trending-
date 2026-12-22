from aiogram import Router

from bot.handlers import analyze, channels, chart, group_guard, menu, models, screener, skills, ta_chart, watches


def build_router() -> Router:
    root = Router(name="root")
    # Порядок важен: личные разделы в группах перехватываются первыми, затем команды и
    # состояния, свободный текст (analyze) — последним.
    root.include_routers(
        group_guard.router,
        menu.router,
        channels.router,
        models.router,
        skills.router,
        watches.router,
        screener.router,
        ta_chart.router,  # /chart и кнопки переключения таймфрейма свечного графика
        chart.router,  # скриншоты — до свободного текста: подпись к фото иначе ушла бы в разбор
        analyze.router,
    )
    return root
