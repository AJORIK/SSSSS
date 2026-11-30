import os

from sqlalchemy import func, select

from .db import Project, Promo, Setting, ShopItem, Task

P = [
    ("🐉", "DRAGON MONEY", "Кешбек", "200 ₽ на баланс после регистрации.", "dragonfart.inf",
     [("ZPPOT", "После регистрации: 200 ₽ на баланс", "вводить после регистрации")]),
    ("🍸", "VODKA", "Фриспины", "300 FS без вейджера.", "vodkac.inf",
     [("fartbarber", "300 FS без вейджера", "вводить при регистрации")]),
    ("🍺", "ПИВО", "Фриспины", "300 FS без вейджера + доп. 100 FS.", "beer.inf",
     [("BARBER", "300 FS без вейджера + доп. 100 FS", "вводить при регистрации")]),
    ("🛢️", "NEFT", "Кешбек", "Кешбек 55%. Все бонусы и кешбеки без вейджера.", "neftc.inf",
     [("BARBER", "Кешбек 55%, все бонусы без вейджера", "вводить при регистрации")]),
    ("⭐", "DUEL", "Рейкбек", "Увеличенный рейкбек по ссылке.", "https://duel.com/r/luckybarber",
     [("—", "Увеличенный рейкбек при регистрации по ссылке", "по реферальной ссылке")]),
    ("🎰", "STAKE", "Рейкбек", "Увеличенный рейкбек по промокоду.", "stake.inf",
     [("barber", "Увеличенный рейкбек", "вводить после регистрации")]),
    ("🎲", "VAVADA", "Фриспины", "100% к депозиту + 100 FS.", "vavada.inf",
     [("—", "100% к депозиту + 100 FS", "по ссылке")]),
]

STREAM_HINT = "Купить бонус в эфире (слот и сумму выбирает зритель или вы). Если бонус закончился в плюсе — отдать зрителю половину выигрыша."


async def seed(s):
    if (await s.execute(select(func.count()).select_from(Project))).scalar():
        return
    for i, (ico, name, cat, descr, url, promos) in enumerate(P):
        s.add(Project(ico=ico, name=name, cat=cat, descr=descr, url=url, sort=i,
                      promos=[Promo(code=c, descr=d, expires=e) for c, d, e in promos]))
    ch, chat, kick = os.getenv("CHANNEL_USERNAME", ""), os.getenv("CHAT_USERNAME", ""), os.getenv("KICK_URL", "kick.com/fartbarber")
    s.add(Task(ico="✈️", title="Подписаться на Telegram-канал", descr="Будьте первыми в курсе новых бонусов, промокодов и розыгрышей.",
               reward=50, url=f"t.me/{ch or 'your_channel'}", kind="sub" if ch else "link", chat_id=f"@{ch}" if ch else "", sort=1))
    s.add(Task(ico="💬", title="Вступить в Telegram-чат", descr="Живое общение, занос-скрины и конкурсы только для участников чата.",
               reward=50, url=f"t.me/{chat or 'your_chat'}", kind="sub" if chat else "link", chat_id=f"@{chat}" if chat else "", sort=2))
    s.add(Task(ico="🟢", title="Подписаться на Kick", descr="Заходите на стримы: бонус-хантики, розыгрыши и активности в эфире.",
               reward=50, url=kick, kind="link", sort=3))
    for i, (ico, name, cat, descr, url, promos) in enumerate(P):
        c = promos[0][0]
        d = "Зарегистрируйтесь по нашей ссылке — бонус активируется автоматически." if c == "—" else f"Зарегистрируйтесь и введите промокод {c}, чтобы получить бонус."
        s.add(Task(ico=ico, title=f"Регистрация в {name}", descr=d, reward=150, url=url, kind="manual", sort=10 + i))
    for i, (ico, n, d, p, st) in enumerate([
        ("🎬", "Бонус на стриме «50/50 плюса»", "Стример покупает бонус в эфире, а вы получаете половину выигрыша при плюсе.", 500, 20),
        ("🎟️", "Бездепозитный промокод", "Эксклюзивный промокод — играть можно без пополнения баланса.", 300, 30),
        ("💵", "Депозит 1000 ₽", "Пополнение вашего игрового баланса на 1000 ₽.", 1200, 10),
        ("💰", "Депозит 2000 ₽", "Пополнение вашего игрового баланса на 2000 ₽.", 2400, 10),
        ("💎", "Депозит 3000 ₽", "Пополнение вашего игрового баланса на 3000 ₽.", 3600, 5)]):
        s.add(ShopItem(ico=ico, name=n, descr=d, price=p, stock=st, alert=(i == 0), instruction=STREAM_HINT if i == 0 else ""))
    s.add(Setting(key="ref_reward", value="50"))
    await s.commit()
