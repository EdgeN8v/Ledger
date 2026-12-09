"""Startup upkeep that keeps existing ledgers in step with code changes."""
import re
from typing import Optional
from sqlalchemy import or_
from sqlalchemy.orm import Session

from app.clock import now_local

from app import models
from app.default_categories import DEFAULT_CATEGORIES
from app.default_categories import TRAVEL_NAME

CAR_KEYWORDS_NOW = next(k for n, _i, _t, k in DEFAULT_CATEGORIES if n == "我的车")
from app.parsers import parse_message


WALLET_ONLY_NOTE = "没对上银行短信(多半是微信零钱付的),不计入"


def sweep_wallet_only(db: Session, ledger_id: Optional[int] = None) -> int:
    """The bank SMS is the record of truth. A WeChat / Alipay notice that no bank SMS joined within half an hour was paid
    from the wallet balance (or a card that sends no SMS): it is set aside, not counted, and says why. If the SMS turns
    up later the two merge and the record counts again."""
    from datetime import timedelta
    q = db.query(models.Transaction).filter(models.Transaction.source == models.TxSource.notification,
                                           models.Transaction.is_transfer.is_(False), models.Transaction.refund_of_id.is_(None),
                                           models.Transaction.category_locked.is_(False),
                                           models.Transaction.created_at < now_local() - timedelta(minutes=30))        # judged by when the server heard of it
    if ledger_id:
        q = q.filter(models.Transaction.ledger_id == ledger_id)
    n = 0
    for t in q.all():
        if "," in (t.sources or ""):
            continue                                        # a bank source is among them
        t.is_transfer, t.needs_review, t.note = True, False, WALLET_ONLY_NOTE
        n += 1
    if n:
        db.commit()
    return n


def ensure_columns(db: Session) -> None:
    """create_all adds tables but never columns: add the ones introduced later (additive only)."""
    from sqlalchemy import inspect, text
    wanted = {"trips": [("auto_key", "VARCHAR"), ("dates_locked", "BOOLEAN DEFAULT FALSE NOT NULL"), ("open_end", "BOOLEAN DEFAULT FALSE NOT NULL")],
              "ledgers": [("sub_lists", "TEXT"), ("loans", "TEXT"), ("home_city", "VARCHAR"), ("family_names", "VARCHAR"), ("trips_enabled", "BOOLEAN DEFAULT TRUE NOT NULL"), ("treat_budget", "NUMERIC(14,2)")],
              "categories": [("sort_order", "INTEGER")],
              "transactions": [("category_locked", "BOOLEAN DEFAULT FALSE NOT NULL"), ("family_card", "BOOLEAN DEFAULT FALSE NOT NULL"), ("car_bucket", "VARCHAR"), ("sub", "VARCHAR"), ("is_treat", "BOOLEAN DEFAULT FALSE NOT NULL"), ("is_one_off", "BOOLEAN DEFAULT FALSE NOT NULL")],
              "merchant_rules": [("sub", "VARCHAR")],
              "raw_events": [("pref_category_id", "INTEGER"), ("pref_sub", "VARCHAR"), ("pref_note", "VARCHAR"), ("device", "VARCHAR"), ("notif_key", "VARCHAR")]}
    insp = inspect(db.get_bind())
    for table, cols in wanted.items():
        have = {c["name"] for c in insp.get_columns(table)}
        for name, ddl in cols:
            if name not in have:
                db.execute(text(f"ALTER TABLE {table} ADD COLUMN {name} {ddl}"))
    db.commit()


def ignore_mileage_notes(db: Session) -> None:
    """After-flight mileage notes were stored as 'failed' payments: they are not payments."""
    from app.flights import MILEAGE
    for ev in db.query(models.RawEvent).filter(models.RawEvent.status == "failed"):
        if MILEAGE.search(ev.text or ""):
            ev.status = "ignored"
    db.commit()


def sync_default_categories(db: Session) -> None:
    """Existing ledgers got their category list at registration. Add categories that were introduced
    later and merge new default keywords into existing ones (a user's own extra keywords are kept)."""
    for ledger in db.query(models.Ledger).all():
        existing = {c.name: c for c in db.query(models.Category).filter(models.Category.ledger_id == ledger.id)}
        for name, icon, tx_type, keywords in DEFAULT_CATEGORIES:
            cat = existing.get(name)
            if cat is None:
                db.add(models.Category(ledger_id=ledger.id, name=name, icon=icon, tx_type=tx_type, keywords=keywords))
                continue
            have = [k.strip() for k in (cat.keywords or "").split(",") if k.strip()]
            extra = [k for k in keywords.split(",") if k and k not in have]
            if extra:
                cat.keywords = ",".join(have + extra)
    db.commit()


def backfill_balances(db: Session) -> None:
    """Rebuild account balances from stored bank SMS (oldest first), so balances exist for messages that
    arrived before accounts were a feature. Never overwrites a newer balance."""
    events = (
        db.query(models.RawEvent)
        .filter(models.RawEvent.source == "sms", models.RawEvent.status.in_(("created", "merged")))
        .order_by(models.RawEvent.posted_at)
        .all()
    )
    for ev in events:
        parsed = parse_message("sms", ev.title or "", ev.text or "", ev.posted_at)
        if not parsed or parsed.balance is None or not parsed.account_hint:
            continue
        when = parsed.occurred_at or ev.posted_at
        acct = (
            db.query(models.Account)
            .filter(models.Account.ledger_id == ev.ledger_id, models.Account.name == parsed.account_hint)
            .first()
        )
        if acct is None:
            acct = models.Account(ledger_id=ev.ledger_id, name=parsed.account_hint, kind="bank")
            db.add(acct)
            db.flush()
        if acct.balance_at is None or when >= acct.balance_at:
            acct.balance, acct.balance_at = parsed.balance, when
    db.commit()


def relink_orphan_refunds(db: Session) -> None:
    """Pair refunds with purchases (including partial and split refunds) whenever the server starts."""
    from app.refunds import relink_orphans
    relink_orphans(db)
    db.commit()
def sync_refund_categories(db: Session, ledger_id: Optional[int] = None, commit: bool = True) -> int:
    """A refund always belongs to the category of the purchase it cancels (keeps category totals netting out).
    Returns how many refunds were moved. Needs the session flushed if the purchases were just changed."""
    from sqlalchemy.orm import aliased
    O = aliased(models.Transaction)
    T = models.Transaction
    q = (db.query(T, O.category_id).join(O, T.refund_of_id == O.id)
         .filter(O.category_id.isnot(None), (T.category_id.is_(None)) | (T.category_id != O.category_id)))
    if ledger_id is not None:
        q = q.filter(T.ledger_id == ledger_id)
    n = 0
    for refund, category_id in q.all():
        refund.category_id = category_id
        n += 1
    if commit:
        db.commit()
    return n


def recategorize_uncategorized(db: Session) -> None:
    """Records the user has not confirmed (no category yet, or flagged for review) get a fresh pick whenever
    the keyword lists or learned rules improve. A record the user edited has needs_review=False and is never
    touched."""
    from app.routers.ingest import _pick_category
    rows = (
        db.query(models.Transaction)
        .filter(models.Transaction.is_transfer.is_(False), models.Transaction.refund_of_id.is_(None),
                (models.Transaction.category_id.is_(None)) | (models.Transaction.needs_review.is_(True)))
        .all()
    )
    for t in rows:
        cat, guessed = _pick_category(db, t.ledger_id, t.tx_type.value, t.merchant, t.raw_text or "", t.amount, t.occurred_at)
        if cat:
            t.category_id = cat.id
            t.needs_review = bool(guessed or not t.merchant)
    db.commit()


def flag_existing_refunds(db: Session) -> None:
    """Older rows predate the is_refund column: a refund is an income record paired with a purchase or whose
    message says 退货/退款 (a 退库 tax refund is real income and is left alone)."""
    import re
    pat = re.compile(r"退货|退款|已退")
    for t in db.query(models.Transaction).filter(models.Transaction.tx_type == models.TxType.income,
                                                 models.Transaction.is_refund.is_(False)).all():
        if t.refund_of_id or (t.raw_text and pat.search(t.raw_text)):
            t.is_refund = True
    db.commit()


CAR_COST = re.compile("加油|石化|石油|海油|壳牌|保养|机油|修车|汽修|汽车服务|汽配|轮胎|4S|年检|违章|车险|洗车|汽车美容|停车|车位|车场|ETC|高速|路桥|过路|服务区|车品|汽车用品|踏板|充电")


def split_car_costs(db: Session) -> None:
    """Run once, when the ledger gets its 'my car' category: what keeping the car costs (fuel, repairs, parking, tolls,
    parts, insurance) leaves 'travel' (taxis, trains, planes), which stays as it was. Never touches the user's own choices
    afterwards: the check is 'does the category exist yet'."""
    from app.fixed import load
    import json as _json
    for ledger in db.query(models.Ledger).all():
        cats = {c.name: c for c in db.query(models.Category).filter(models.Category.ledger_id == ledger.id)}
        travel = cats.get(TRAVEL_NAME)
        if travel is None or "我的车" in cats:
            continue
        mine = models.Category(ledger_id=ledger.id, name="我的车", icon="🚘", tx_type=models.TxType.expense, keywords="")
        for name, icon, tx_type, keywords in DEFAULT_CATEGORIES:
            if name == "我的车":
                mine.keywords = keywords
        db.add(mine)
        db.flush()
        for t in db.query(models.Transaction).filter(models.Transaction.ledger_id == ledger.id, models.Transaction.category_id == travel.id,
                                                    models.Transaction.tx_type == models.TxType.expense).all():
            if CAR_COST.search(f"{t.merchant or ''} {t.note or ''}") and not t.trip_id:
                t.category_id = mine.id
        for r in db.query(models.MerchantRule).filter(models.MerchantRule.ledger_id == ledger.id, models.MerchantRule.category_id == travel.id):
            if CAR_COST.search(r.pattern or ""):
                r.category_id = mine.id
        items = load(ledger)
        for it in items:
            if it.get("category") == TRAVEL_NAME and CAR_COST.search(it.get("name", "")):
                it["category"] = "我的车"
        if items:
            ledger.fixed_items = _json.dumps(items, ensure_ascii=False)
    db.commit()


def merge_car_and_transport(db: Session) -> None:
    """Everything on the road is one category now (the user drives to work, trains and planes are rare): move
    '交通' into '车辆', rename it, and remove the emptied category."""
    for ledger in db.query(models.Ledger).all():
        by_name = {c.name: c for c in db.query(models.Category).filter(models.Category.ledger_id == ledger.id)}
        car, trans = by_name.get("车辆") or by_name.get(TRAVEL_NAME), by_name.get("交通")
        if car is None:
            continue
        if trans is not None and trans.id != car.id:
            have = [k.strip() for k in (car.keywords or "").split(",") if k.strip()]
            car.keywords = ",".join(have + [k.strip() for k in (trans.keywords or "").split(",") if k.strip() and k.strip() not in have])
            db.query(models.Transaction).filter(models.Transaction.category_id == trans.id).update({"category_id": car.id})
            db.query(models.MerchantRule).filter(models.MerchantRule.category_id == trans.id).update({"category_id": car.id})
            db.flush()
            db.delete(trans)
        car.name = TRAVEL_NAME
    db.commit()


def apply_fixed_items(db: Session) -> None:
    """The user's fixed commitments are facts they stated (mum's allowance, the rent), so payments matching them are
    filed under the item's category even if an earlier guess put them elsewhere."""
    from app.fixed import category_name_for, load
    for ledger in db.query(models.Ledger).all():
        items = load(ledger)
        if not items:
            continue
        cats = {c.name: c.id for c in db.query(models.Category).filter(models.Category.ledger_id == ledger.id)}
        for t in db.query(models.Transaction).filter(models.Transaction.ledger_id == ledger.id,
                                                    models.Transaction.tx_type == models.TxType.expense,
                                                    models.Transaction.is_transfer.is_(False),
                                                    models.Transaction.refund_of_id.is_(None)).all():
            if t.category_locked:
                continue
            name = category_name_for(items, "expense", t.amount, t.merchant, t.raw_text or "", t.occurred_at)
            if name and name in cats and t.category_id != cats[name]:
                t.category_id = cats[name]
                t.needs_review = False
    db.commit()


def normalise_merchant_rules(db: Session) -> None:
    """Rules learned before the channel prefix was stripped ("微信支付-xx") are rewritten to the bare shop name."""
    from app.merchants import shop_core
    seen = {}
    for r in db.query(models.MerchantRule).order_by(models.MerchantRule.id).all():
        core = shop_core(r.pattern)
        if len(core) < 2 or core == r.pattern:
            continue
        key = (r.ledger_id, core)
        clash = seen.get(key) or db.query(models.MerchantRule).filter(
            models.MerchantRule.ledger_id == r.ledger_id, models.MerchantRule.pattern == core).first()
        if clash is not None and clash.id != r.id:
            db.delete(r)
        else:
            r.pattern = core
            seen[key] = r
    db.commit()


def fix_keyword_conflicts(db: Session) -> None:
    """Keywords that were moved between categories must also move in ledgers that already have the old list:
    a travel agency ("携程") is travel, not entertainment."""
    # the car's own costs moved to their own category: they must not also sit in the travel keyword list
    car_words = {k.strip() for k in CAR_KEYWORDS_NOW.split(",")} - {"高德打车", "租车", "代驾"}
    for ledger in db.query(models.Ledger).all():
        trv = db.query(models.Category).filter(models.Category.ledger_id == ledger.id, models.Category.name == TRAVEL_NAME).first()
        mine = db.query(models.Category).filter(models.Category.ledger_id == ledger.id, models.Category.name == "我的车").first()
        if trv and trv.keywords and mine:
            trv.keywords = ",".join(k for k in trv.keywords.split(",") if k.strip() and k.strip() not in car_words and k.strip() not in {"充电宝", "电动车", "蔚来", "小鹏", "理想", "特斯拉", "汽车", "车辆"})
    for ledger in db.query(models.Ledger).all():          # "妈妈菜" is a restaurant: a bare "妈妈" must not make a meal "family"
        fam = db.query(models.Category).filter(models.Category.ledger_id == ledger.id, models.Category.name == "家人").first()
        if fam and fam.keywords:
            fam.keywords = ",".join(k for k in fam.keywords.split(",") if k.strip() and k.strip() not in {"妈妈", "爸妈", "父母"})
    moved_to_stay = {"酒店", "民宿", "美团酒店"}
    for ledger in db.query(models.Ledger).all():
        ent2 = db.query(models.Category).filter(models.Category.ledger_id == ledger.id, models.Category.name == "娱乐").first()
        if ent2 and ent2.keywords:
            ent2.keywords = ",".join(k for k in ent2.keywords.split(",") if k.strip() and k.strip() not in moved_to_stay)
    for ledger in db.query(models.Ledger).all():
        ent = db.query(models.Category).filter(models.Category.ledger_id == ledger.id, models.Category.name == "娱乐").first()
        if ent and ent.keywords:
            ent.keywords = ",".join(k for k in ent.keywords.split(",") if k.strip() and k.strip() != "携程")
    # the same word in two categories is decided by list order; keep each shop in exactly one place
    for ledger in db.query(models.Ledger).all():
        shop = db.query(models.Category).filter(models.Category.ledger_id == ledger.id, models.Category.name == "购物").first()
        if shop and shop.keywords:
            shop.keywords = ",".join(k for k in shop.keywords.split(",") if k.strip() and k.strip() != "盒马")
    db.commit()


def restructure_categories(db: Session) -> None:
    """One-off, safe to repeat: travel is now "交通/酒店" and takes over lodging; daily goods are part of shopping."""
    import json as _json
    from app.fixed import load
    old_travel = "车辆出行"
    for ledger in db.query(models.Ledger).all():
        cats = {c.name: c for c in db.query(models.Category).filter(models.Category.ledger_id == ledger.id)}

        def merge(src, dst, sub):
            have = [k.strip() for k in (dst.keywords or "").split(",") if k.strip()]
            dst.keywords = ",".join(have + [k.strip() for k in (src.keywords or "").split(",") if k.strip() and k.strip() not in have])
            db.query(models.Transaction).filter(models.Transaction.category_id == src.id).update({"category_id": dst.id, "sub": sub})
            db.query(models.MerchantRule).filter(models.MerchantRule.category_id == src.id).update({"category_id": dst.id, "sub": sub})
            db.flush()
            db.delete(src)

        travel = cats.get(TRAVEL_NAME) or cats.get(old_travel)
        if travel is not None and travel.name != TRAVEL_NAME:
            travel.name, travel.icon = TRAVEL_NAME, "\U0001f9f3"
        if cats.get("住宿") is not None:
            if travel is None:
                cats["住宿"].name, cats["住宿"].icon = TRAVEL_NAME, "\U0001f9f3"
            else:
                merge(cats["住宿"], travel, "酒店")
        shop = cats.get("购物")
        if cats.get("日用") is not None and shop is not None:
            merge(cats["日用"], shop, "日用")
        items = load(ledger)
        moved = {old_travel: TRAVEL_NAME, "住宿": TRAVEL_NAME, "日用": "购物"}
        if any(it.get("category") in moved for it in items):
            for it in items:
                it["category"] = moved.get(it.get("category"), it.get("category"))
            ledger.fixed_items = _json.dumps(items, ensure_ascii=False)
    db.commit()


def flag_family_card(db: Session) -> None:
    """One-off backfill: existing transactions whose raw text already says Alipay's family-card phrase were created
    before that detection existed and were never marked. Safe to run every startup (idempotent)."""
    from app.routers.ingest import _FAMILY_CARD
    (db.query(models.Transaction)
     .filter(models.Transaction.family_card.is_(False), models.Transaction.raw_text.contains("亲情卡消费"))
     .update({models.Transaction.family_card: True}, synchronize_session=False))
    db.commit()


def rename_old_subs(db: Session) -> None:
    """One-off: shorten/rename sub-category labels (电子产品->数码, 日用品->日用, 砂/尿垫->狗砂); rewrite anywhere they
    were already stored - transactions and the learned merchant rules. Safe to run every startup."""
    renames = {"电子产品": "数码", "日用品": "日用", "砂/尿垫": "狗砂", "尿垫": "狗砂"}
    for old, new in renames.items():
        db.query(models.Transaction).filter(models.Transaction.sub == old).update({models.Transaction.sub: new}, synchronize_session=False)
        db.query(models.MerchantRule).filter(models.MerchantRule.sub == old).update({models.MerchantRule.sub: new}, synchronize_session=False)
    db.commit()


def reclassify_fruit(db: Session) -> None:
    """One-off: 水果/酸奶 split out of 食材 and 零食 as its own 餐饮 sub-category (also covers the earlier, narrower "水果"
    label). Move transactions and learned merchant rules that are plainly fruit or yogurt over to it. Never touches a
    locked transaction."""
    from app.subcats import _FRUIT, _hay
    for ledger in db.query(models.Ledger).all():
        (db.query(models.Transaction).filter(models.Transaction.ledger_id == ledger.id, models.Transaction.sub == "水果")
         .update({models.Transaction.sub: "水果/酸奶"}, synchronize_session=False))
        (db.query(models.MerchantRule).filter(models.MerchantRule.ledger_id == ledger.id, models.MerchantRule.sub == "水果")
         .update({models.MerchantRule.sub: "水果/酸奶"}, synchronize_session=False))
        for t in (db.query(models.Transaction)
                  .join(models.Category, models.Category.id == models.Transaction.category_id)
                  .filter(models.Transaction.ledger_id == ledger.id, models.Category.name == "餐饮",
                          models.Transaction.sub.in_(["食材", "零食", None]), models.Transaction.category_locked.is_(False))):
            if any(w and w in _hay(t.merchant, t.note) for w in _FRUIT):
                t.sub = "水果/酸奶"
        for r in db.query(models.MerchantRule).filter(models.MerchantRule.ledger_id == ledger.id, models.MerchantRule.sub.in_(["食材", "零食"])):
            if any(w and w in (r.pattern or "") for w in _FRUIT):
                r.sub = "水果/酸奶"
    db.commit()


def split_us_nodes(db: Session) -> None:
    """One-off: two US nodes (Kila, 干杯) are two subs, each linked to its own fixed item, instead of one 美国节点."""
    import json
    from app import subcats
    for l in db.query(models.Ledger).all():
        base = subcats.subs_of(l.id, "订阅服务")
        if "美国节点" not in base:
            continue
        new = []
        for x in base:
            new += ["美国Kila", "美国干杯"] if x == "美国节点" else [x]
        subcats.save_list(db, l, "订阅服务", new)
        items = json.loads(l.fixed_items or "[]")
        for it in items:
            links = [x for x in (it.get("match_sub") or []) if x != "美国节点"]
            if it["name"].endswith("Kila"):
                links.append("美国Kila")
            elif it["name"].endswith("干杯"):
                links.append("美国干杯")
            if links:
                it["match_sub"] = links
            else:
                it.pop("match_sub", None)
        l.fixed_items = json.dumps(items, ensure_ascii=False)
        cat = db.query(models.Category).filter(models.Category.ledger_id == l.id, models.Category.name == "订阅服务").first()
        if cat:
            for t in db.query(models.Transaction).filter(models.Transaction.ledger_id == l.id, models.Transaction.category_id == cat.id, models.Transaction.sub == "美国节点"):
                t.sub = "美国Kila" if "朱勇" in f"{t.merchant or ''} {t.note or ''} {t.raw_text or ''}" else "美国干杯"
    db.commit()


def retire_business_trips(db: Session) -> None:
    """Reimbursement tracking is gone: trips that were business trips become ordinary trips (their purchases now
    count as the spending they were). Safe to run any number of times."""
    n = db.query(models.Trip).filter(models.Trip.kind != "personal").update({models.Trip.kind: "personal"}, synchronize_session=False)
    if n:
        db.commit()


_BANK_SUFFIX = ("电子汇出", "电子汇入", "汇出", "汇入", "转账", "转入", "转出")


def is_own_name(names: list[str], merchant) -> bool:
    """Money to/from the account holder's own name (or the spouse's) is a move between own accounts. Banks write the
    payee as the bare name, '微信转账-兔兔' or 'name + 电子汇出'."""
    if not merchant:
        return False
    m = merchant.strip()
    tail = m.split("-")[-1].strip()
    return any(n == m or (n == tail and m.startswith(("微信转账", "转账"))) or (m.startswith(n) and m[len(n):] in _BANK_SUFFIX) for n in names)


def flag_own_name_transfers(db: Session) -> None:
    """Payments to / from the user's own or the spouse's name that were filed as spending or income (e.g. '马方怡电子汇出')
    become transfers. Safe to run any number of times."""
    n = 0
    for l in db.query(models.Ledger).all():
        names = [x.strip() for x in f"{l.owner_names or ''},{l.family_names or ''}".split(",") if x.strip()]
        if not names:
            continue
        for t in db.query(models.Transaction).filter(models.Transaction.ledger_id == l.id, models.Transaction.is_transfer.is_(False),
                                                     models.Transaction.refund_of_id.is_(None), models.Transaction.merchant.isnot(None)):
            if is_own_name(names, t.merchant):
                t.is_transfer, t.needs_review = True, False
                n += 1
    if n:
        db.commit()


def adopt_deleted_subs(db: Session) -> None:
    """A sub-category the user deleted before deleted ones were remembered: payments still carry its name, so it is
    recorded as deleted (not offered, but kept on those payments and restorable) instead of being tidied away.
    Safe to run any number of times."""
    from app import subcats
    for l in db.query(models.Ledger).all():
        names = {c.id: c.name for c in db.query(models.Category).filter(models.Category.ledger_id == l.id, models.Category.tx_type == models.TxType.expense)}
        found: dict = {}
        for cid, sub in (db.query(models.Transaction.category_id, models.Transaction.sub)
                         .filter(models.Transaction.ledger_id == l.id, models.Transaction.sub.isnot(None)).distinct()):
            name = names.get(cid)
            if not name or name == subcats.CAR or not subcats.subs_of(l.id, name):
                continue
            if sub not in subcats.subs_of(l.id, name) and sub not in subcats.retired_of(l.id, name):
                found.setdefault(name, []).append(sub)
        for name, subs in found.items():
            subcats.save_list(db, l, "~" + name, subcats.retired_of(l.id, name) + subs)
    db.commit()


SPLIT_NOTE = "一次付款被支付宝拆成了几笔订单,已按订单记,这条银行扣款不重复计入"


def reconcile_split_payments(db: Session, ledger_id: Optional[int] = None, hours: int = 72) -> int:
    """One bank deduction can be announced by Alipay as several separate orders (a basket split over shops, a threshold-
    discount top-up item later refunded ...): the bank SMS then says 445.93 while the notices say 174.52 and 271.41, and no
    notice matches the SMS by amount. The result used to be both counted. When the orders of one minute-window that no bank
    SMS has joined add up EXACTLY to a bank deduction, the orders are the record (each keeps its own note, category and
    refund) and the bank line is set aside, saying why. Runs after every ingest and at startup; safe to repeat."""
    from datetime import timedelta
    from decimal import Decimal
    from itertools import combinations
    T = models.Transaction
    since = now_local() - timedelta(hours=hours)
    q = db.query(T).filter(T.source == models.TxSource.sms, T.tx_type == models.TxType.expense, T.is_transfer.is_(False),
                           T.refund_of_id.is_(None), T.is_refund.is_(False), T.created_at >= since)
    if ledger_id:
        q = q.filter(T.ledger_id == ledger_id)
    done = 0
    for bank in q.order_by(T.id).all():
        if "," in (bank.sources or "") or not (bank.sources or "").startswith("sms:"):
            continue                                                 # a wallet notice already joined it: nothing is split
        window = timedelta(minutes=10)
        pool = (db.query(T).filter(T.ledger_id == bank.ledger_id, T.id != bank.id, T.source == models.TxSource.notification,
                                   T.tx_type == models.TxType.expense, T.refund_of_id.is_(None),
                                   T.is_refund.is_(False), T.amount < bank.amount,
                                   # a notice already set aside as "no bank SMS" counts again when the sum shows its SMS exists
                                   or_(T.is_transfer.is_(False), T.note == WALLET_ONLY_NOTE),
                                   T.occurred_at >= bank.occurred_at - window, T.occurred_at <= bank.occurred_at + window)
                .order_by(T.id).all())
        pool = [t for t in pool if "," not in (t.sources or "") and not (t.sources or "").startswith("sms:")][:8]
        chosen = None
        for n in range(2, len(pool) + 1):
            for combo in combinations(pool, n):
                if sum((t.amount for t in combo), Decimal(0)) == bank.amount:
                    chosen = combo
                    break
            if chosen:
                break
        if not chosen:
            continue
        for t in chosen:
            seen = set(filter(None, (t.sources or "").split(",")))
            seen.add(bank.sources)
            t.sources = ",".join(sorted(seen))
            if not (t.merchant or "").strip() and bank.merchant:
                t.merchant = bank.merchant
            if bank.account_hint and not t.account_hint:
                t.account_hint = bank.account_hint
            t.raw_text = f"{t.raw_text or ''}\n---\n{bank.raw_text or ''}".strip()
            if t.note == WALLET_ONLY_NOTE:
                t.is_transfer, t.note = False, None
        bank.is_transfer, bank.needs_review, bank.note = True, False, SPLIT_NOTE
        # refunds that were filed against the whole bank deduction belong to the order they actually returned: a refund (or a
        # few part-refunds) adding up exactly to one order's amount moves to that order
        gone = db.query(T).filter(T.ledger_id == bank.ledger_id, T.refund_of_id == bank.id, T.is_refund.is_(True)).order_by(T.id).all()
        for order in sorted(chosen, key=lambda t: -t.amount):
            if not gone:
                break
            for n in range(1, min(len(gone), 4) + 1):
                hit = next((c for c in combinations(gone, n) if sum((r.amount for r in c), Decimal(0)) == order.amount), None)
                if hit:
                    for r in hit:
                        r.refund_of_id = order.id
                    gone = [r for r in gone if r not in hit]
                    break
        done += 1
    if done:
        db.commit()
    return done
