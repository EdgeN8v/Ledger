import os
from datetime import datetime, timezone, timedelta

os.environ["DATABASE_URL"] = "sqlite:///./test_ledger.db"
os.environ["REGISTRATION_OPEN"] = "true"
os.environ["SCHEDULER_ENABLED"] = "false"

import pytest
from fastapi.testclient import TestClient

from app import models
from app.database import Base, engine
from app.main import app
from app.parsers import parse_message, looks_financial

CN = timezone(timedelta(hours=8))
CCB = "[39条]【建设银行】您账户1234于10月6日21:25向支付宝-淘宝-某店铺充值支出2元,可用余额800.00元。"


def ms(y, mo, d, h, mi):
    return int(datetime(y, mo, d, h, mi, tzinfo=CN).timestamp() * 1000)


@pytest.fixture()
def client():
    from app import subcats
    subcats._OVR.clear()
    Base.metadata.drop_all(bind=engine)
    Base.metadata.create_all(bind=engine)
    c = TestClient(app)
    tok = c.post("/auth/register", json={"username": "u", "password": "p", "display_name": "U"}).json()["access_token"]
    c.headers["Authorization"] = f"Bearer {tok}"
    return c


def test_ccb_sms_amount_is_the_payment_not_the_balance():
    p = parse_message("sms", "建设银行", CCB, datetime(2026, 10, 6, 21, 25))
    assert str(p.amount) == "2"
    assert p.tx_type == "expense"
    assert p.occurred_at == datetime(2026, 10, 6, 21, 25)
    assert p.account_hint == "建设银行1234"
    assert p.merchant == "支付宝-淘宝-某店铺"


def test_income_sms():
    t = "【建设银行】您账户1234于10月7日09:10收入人民币5,000.00元,可用余额8811.96元。"
    p = parse_message("sms", "建设银行", t, datetime(2026, 10, 7, 9, 10))
    assert p.tx_type == "income" and str(p.amount) == "5000.00"


def test_otp_and_chatter_are_ignored():
    assert parse_message("sms", "x", "【建设银行】验证码123456,支出2元请勿泄露", datetime.now()) is None
    assert not looks_financial("今晚吃什么")


def test_ingest_creates_then_dedupes_resend(client):
    body = {"source": "com.android.mms", "title": "建设银行", "text": CCB, "posted_at_ms": ms(2026, 10, 6, 21, 25)}
    r1 = client.post("/ingest", json=body).json()
    assert r1["status"] == "created" and r1["transaction"]["amount"] in ("2", "2.00", 2)
    r2 = client.post("/ingest", json=body).json()
    assert r2["status"] == "duplicate"
    assert len(client.get("/transactions").json()) == 1


def test_same_text_reposted_a_minute_later_is_not_a_second_record(client):
    base = {"source": "com.android.mms", "title": "建设银行", "text": CCB}
    client.post("/ingest", json={**base, "posted_at_ms": ms(2026, 10, 6, 21, 25)})
    r = client.post("/ingest", json={**base, "posted_at_ms": ms(2026, 10, 6, 21, 26)}).json()
    assert r["status"] == "duplicate"
    assert len(client.get("/transactions").json()) == 1


def test_wallet_notification_and_bank_sms_merge_into_one(client):
    wx = {"source": "com.tencent.mm", "title": "微信支付", "text": "微信支付: 已支付¥2.00 向某店铺付款",
          "posted_at_ms": ms(2026, 10, 6, 21, 25)}
    r1 = client.post("/ingest", json=wx).json()
    assert r1["status"] == "created"
    sms = {"source": "com.android.mms", "title": "建设银行", "text": CCB, "posted_at_ms": ms(2026, 10, 6, 21, 26)}
    r2 = client.post("/ingest", json=sms).json()
    assert r2["status"] == "merged"
    txs = client.get("/transactions").json()
    assert len(txs) == 1
    assert "wechat" in txs[0]["sources"] and "sms:建设银行" in txs[0]["sources"]


def test_two_purchases_from_one_source_stay_two_records(client):
    a = "【建设银行】您账户1234于10月6日12:00在星巴克消费支出30元,可用余额100元。"
    b = "【建设银行】您账户1234于10月6日12:03在瑞幸消费支出30元,可用余额70元。"
    client.post("/ingest", json={"source": "sms", "title": "建设银行", "text": a, "posted_at_ms": ms(2026, 10, 6, 12, 0)})
    r = client.post("/ingest", json={"source": "sms", "title": "建设银行", "text": b, "posted_at_ms": ms(2026, 10, 6, 12, 3)}).json()
    assert r["status"] == "created"
    assert len(client.get("/transactions").json()) == 2


def test_unparsed_payment_like_text_lands_in_failed_list(client):
    r = client.post("/ingest", json={"source": "com.tencent.mm", "title": "微信支付",
                                     "text": "你有一笔新的付款 88.8元 请查看", "posted_at_ms": ms(2026, 10, 6, 10, 0)}).json()
    # either parsed by the generic wallet template or stored for review; it must never be lost
    assert r["status"] in ("created", "failed")


def test_learned_merchant_category(client):
    cats = {c["name"]: c["id"] for c in client.get("/categories").json()}
    sms = lambda m, t: {"source": "sms", "title": "建设银行", "posted_at_ms": ms(2026, 10, 6, 12, m),
                        "text": f"【建设银行】您账户1234于10月6日12:{m:02d}向{t}支出18元,可用余额100元。"}
    tx = client.post("/ingest", json=sms(0, "神秘小店")).json()["transaction"]
    assert tx["needs_review"] is True
    client.put(f"/transactions/{tx['id']}", json={"category_id": cats["餐饮"]})
    tx2 = client.post("/ingest", json=sms(40, "神秘小店")).json()["transaction"]
    assert tx2["category_id"] == cats["餐饮"] and tx2["needs_review"] is False


def test_there_is_no_invite_code_and_nobody_can_join_the_ledger(client):
    assert "invite_code" not in client.get("/auth/me").json()
    r = client.post("/auth/join", json={"username": "w", "password": "p", "display_name": "W", "invite_code": "x"})
    assert r.status_code in (404, 405)


def test_sms_group_counter_change_is_not_a_new_record(client):
    base = {"source": "com.android.mms", "title": "建设银行"}
    a = CCB
    b = CCB.replace("[39条]", "[40条]")
    client.post("/ingest", json={**base, "text": a, "posted_at_ms": ms(2026, 10, 6, 21, 25)})
    r = client.post("/ingest", json={**base, "text": b, "posted_at_ms": ms(2026, 10, 6, 21, 27)}).json()
    assert r["status"] == "duplicate"
    assert len(client.get("/transactions").json()) == 1


def _sms(client, text, h, m, day=6):
    return client.post("/ingest", json={"source": "com.android.mms", "title": "银行", "text": text,
                                        "posted_at_ms": ms(2026, 10, day, h, m)}).json()


def test_balance_is_tracked_per_card_and_totalled(client):
    _sms(client, "【建设银行】您账户1234于10月6日21:25向淘宝支出2元,可用余额800.00元。", 21, 25)
    _sms(client, "【建设银行】您账户1234于10月6日23:07向京东支出19.9元,可用余额780.06元。", 23, 7)
    _sms(client, "【交通银行】您尾号5678的储蓄卡于10月5日09:30消费人民币10.00元,余额500.00元。", 9, 30, day=5)
    ov = client.get("/accounts").json()
    by = {a["name"]: a for a in ov["accounts"]}
    assert float(by["建设银行1234"]["balance"]) == 780.06
    assert float(by["交通银行5678"]["balance"]) == 500.0
    assert float(ov["total"]) == 1280.06


def test_older_sms_never_overwrites_a_newer_balance(client):
    _sms(client, "【建设银行】您账户1234于10月6日23:07向京东支出19.9元,可用余额780.06元。", 23, 7)
    _sms(client, "【建设银行】您账户1234于10月6日21:25向淘宝支出2元,可用余额800.00元。", 21, 25)
    by = {a["name"]: a for a in client.get("/accounts").json()["accounts"]}
    assert float(by["建设银行1234"]["balance"]) == 780.06


def test_manual_account_counts_in_total(client):
    client.post("/accounts", json={"name": "微信零钱", "kind": "wallet", "balance": "120.50"})
    assert float(client.get("/accounts").json()["total"]) == 120.5


def test_refund_cancels_the_expense_in_summary(client):
    _sms(client, "【建设银行】您账户1234于10月6日23:07向京东支付-京东商城支出19.9元,可用余额780.06元。", 23, 7)
    r = _sms(client, "【建设银行】您账户1234于10月8日10:00收到京东支付-京东商城退款收入19.9元,可用余额3812.00元。", 10, 0, day=8)
    assert r["transaction"]["refund_of_id"] is not None
    s = client.get("/transactions/summary/monthly", params={"year": 2026, "month": 10}).json()
    assert float(s["total_expense"]) == 0.0
    assert float(s["total_income"]) == 0.0
    assert s["by_category"] == []
    by = {a["name"]: a for a in client.get("/accounts").json()["accounts"]}
    assert float(by["建设银行1234"]["balance"]) == 3812.0


def test_unflagged_deposit_can_be_manually_linked_as_a_refund(client):
    # a generic "存入...附言:他行代发" SMS has no "退" keyword, so the parser never tries to pair it - the
    # user still has to be able to say "this income is actually the refund of that purchase"
    buy = _sms(client, "【建设银行】您账户1234于9月22日15:46向易宝支付-浦发银行信用卡还款支出360元,可用余额900元。", 15, 46, day=22)
    dep = _sms(client, "【建设银行】您账户1234于10月21日16:46存入360元,可用余额1260元。附言：他行代发。", 16, 46, day=21)
    assert dep["transaction"]["refund_of_id"] is None and dep["transaction"]["needs_review"] is True
    r = client.put(f"/transactions/{dep['transaction']['id']}", json={"refund_of_id": buy["transaction"]["id"]}).json()
    assert r["refund_of_id"] == buy["transaction"]["id"] and r["needs_review"] is False
    assert r["category_id"] == buy["transaction"]["category_id"]
    s = client.get("/transactions/summary/monthly", params={"year": 2026, "month": 10}).json()
    assert float(s["total_expense"]) == 0.0 and float(s["total_income"]) == 0.0   # netted off, like any other refund
    assert client.put(f"/transactions/{dep['transaction']['id']}",
                       json={"refund_of_id": 999999}).status_code == 400


def test_refund_candidates_lists_matching_purchases_by_amount(client):
    dep = _sms(client, "【建设银行】您账户1234于10月21日16:46存入50元,可用余额1260元。附言：他行代发。", 16, 46, day=21)
    cands = client.get(f"/transactions/{dep['transaction']['id']}/refund-candidates").json()
    assert cands == []    # nothing to match yet

    only = _sms(client, "【建设银行】您账户1234于10月6日12:00向京东商城支出50元,可用余额900元。", 12, 0)
    cands = client.get(f"/transactions/{dep['transaction']['id']}/refund-candidates").json()
    assert len(cands) == 1 and cands[0]["id"] == only["transaction"]["id"]

    _sms(client, "【建设银行】您账户1234于10月7日12:00向超市支出50元,可用余额850元。", 12, 0, day=7)
    cands = client.get(f"/transactions/{dep['transaction']['id']}/refund-candidates").json()
    assert len(cands) == 2    # now the user has to pick

    # a purchase after the income arrived can't be what it refunds
    later = _sms(client, "【建设银行】您账户1234于10月22日12:00向沃尔玛支出50元,可用余额800元。", 12, 0, day=22)
    assert later["transaction"]["id"] not in [c["id"] for c in client.get(f"/transactions/{dep['transaction']['id']}/refund-candidates").json()]

    assert client.get(f"/transactions/{only['transaction']['id']}/refund-candidates").status_code == 400   # it's an expense, not an income


def test_refund_candidates_also_finds_the_purchase_of_a_partial_refund(client):
    # a 50 refund on a 163.80 purchase is NOT an exact-amount match, but it's still the right candidate -
    # this is exactly the case the user hit: "没搜到" because the old search only matched the exact amount
    buy = _sms(client, "【建设银行】您账户1234于10月6日12:00向京东商城支出163.80元,可用余额900元。", 12, 0)
    dep = _sms(client, "【建设银行】您账户1234于10月21日16:46存入50元,可用余额1260元。附言：他行代发。", 16, 46, day=21)
    cands = client.get(f"/transactions/{dep['transaction']['id']}/refund-candidates").json()
    assert len(cands) == 1 and cands[0]["id"] == buy["transaction"]["id"]
    client.put(f"/transactions/{dep['transaction']['id']}", json={"refund_of_id": buy["transaction"]["id"]})
    # the purchase still has 113.80 of room left for a further (even exact-amount) refund candidate search
    exact = _sms(client, "【建设银行】您账户1234于10月6日13:00向京东商城支出20元,可用余额880元。", 13, 0)
    dep2 = _sms(client, "【建设银行】您账户1234于10月22日09:00存入20元,可用余额1280元。附言：他行代发。", 9, 0, day=22)
    cands2 = client.get(f"/transactions/{dep2['transaction']['id']}/refund-candidates").json()
    ids = {c["id"] for c in cands2}
    assert exact["transaction"]["id"] in ids and buy["transaction"]["id"] in ids
    assert cands2[0]["id"] == exact["transaction"]["id"]   # the exact-amount match is listed first


def test_refund_candidates_can_be_narrowed_to_a_date_the_user_remembers(client):
    # a small refund amount can match a lot of purchases - the user can narrow by a day they checked in the
    # shopping app instead of scrolling a long list
    for d, h in ((3, 9), (10, 10), (17, 11)):
        _sms(client, f"【建设银行】您账户1234于10月{d}日{h}:00向京东商城支出30元,可用余额900元。", h, 0, day=d)
    dep = _sms(client, "【建设银行】您账户1234于10月21日16:46存入10元,可用余额1260元。附言：他行代发。", 16, 46, day=21)
    assert len(client.get(f"/transactions/{dep['transaction']['id']}/refund-candidates").json()) == 3
    narrowed = client.get(f"/transactions/{dep['transaction']['id']}/refund-candidates",
                           params={"date_from": "2026-10-10", "date_to": "2026-10-10"}).json()
    assert len(narrowed) == 1 and narrowed[0]["occurred_at"].startswith("2026-10-10")


def test_partial_refund_leaves_the_rest_as_expense(client):
    _sms(client, "【建设银行】您账户1234于10月6日12:00向京东商城支出100元,可用余额900元。", 12, 0)
    _sms(client, "【建设银行】您账户1234于10月7日12:00京东商城退款收入40元,可用余额940元。", 12, 0, day=7)
    # the 40 refund cannot be pinned to the 100 purchase by amount, but money coming back is never income:
    # it reduces spending (100 - 40 = 60) and is left flagged for review
    s = client.get("/transactions/summary/monthly", params={"year": 2026, "month": 10}).json()
    assert float(s["total_expense"]) == 60.0 and float(s["total_income"]) == 0.0


def test_specific_keyword_beats_generic(client):
    cats = {c["name"]: c["id"] for c in client.get("/categories").json()}
    r = _sms(client, "【建设银行】您账户1234于10月6日12:00向京东健康-大药房支出30元,可用余额900元。", 12, 0)
    assert r["transaction"]["category_id"] == cats["医疗"]
    r = _sms(client, "【建设银行】您账户1234于10月6日13:00向美团外卖-神秘小店支出25元,可用余额875元。", 13, 0)
    assert r["transaction"]["category_id"] == cats["餐饮"]


def test_real_alipay_notifications(client):
    pay = client.post("/ingest", json={"source": "com.eg.android.AlipayGphone", "title": "交易提醒",
                                       "text": "你有一笔39.90元的支出，领立减1.08元权益。",
                                       "posted_at_ms": ms(2026, 10, 6, 23, 20)}).json()
    assert pay["status"] == "created" and float(pay["transaction"]["amount"]) == 39.9
    assert pay["transaction"]["tx_type"] == "expense"
    # the bank SMS for the same payment merges into it instead of becoming a second record
    sms = _sms(client, "【建设银行】您账户1234于10月6日23:20向支付宝-淘宝-鸡蛋店支出39.9元,可用余额3752.16元。", 23, 21)
    assert sms["status"] == "merged"
    ref = client.post("/ingest", json={"source": "com.eg.android.AlipayGphone", "title": "退款提醒",
                                       "text": "你收到一笔39.90元退款，点此查看账单详情！",
                                       "posted_at_ms": ms(2026, 10, 6, 23, 40)}).json()
    assert ref["transaction"]["refund_of_id"] == pay["transaction"]["id"]
    s = client.get("/transactions/summary/monthly", params={"year": 2026, "month": 10}).json()
    assert float(s["total_expense"]) == 0.0


def test_payment_page_popup_suggests_a_learned_shop_rule(client):
    cats = {c["name"]: c["id"] for c in client.get("/categories").json()}
    # unknown payee: nothing to suggest yet
    fresh = client.post("/ingest", json={"source": "screen:alipay", "title": "",
                                         "text": "艾享**店\n支出10.9元\n自动扣款成功", "posted_at_ms": ms(2026, 10, 23, 12, 8)}).json()
    assert fresh["suggested_category_id"] is None and fresh["suggested_sub"] is None
    # teach the shop a category + sub, the way confirming it in the app would
    _sms(client, "【建设银行】您账户1234于10月6日10:00向支付宝-天猫-艾享**店支出10.9元,可用余额900元。", 10, 0)
    t = client.get("/transactions").json()[0]
    assert client.put(f"/transactions/{t['id']}", json={"category_id": cats["购物"], "sub": "日用"}).status_code == 200
    # the next time this shop's page is read, the popup gets back the learned category + sub to pre-select
    again = client.post("/ingest", json={"source": "screen:alipay", "title": "",
                                         "text": "艾享**店\n支出5.0元\n自动扣款成功", "posted_at_ms": ms(2026, 10, 24, 9, 0)}).json()
    assert again["suggested_category_id"] == cats["购物"] and again["suggested_sub"] == "日用"


def test_alipay_payment_notice_carries_what_the_popup_needs(client):
    cats = {c["name"]: c["id"] for c in client.get("/categories").json()}
    # the real 免密支付 case: Taobao's page only said "免密支付中", the Alipay notice is the first sign of the payment
    pay = client.post("/ingest", json={"source": "com.eg.android.AlipayGphone", "title": "交易提醒",
                                       "text": "你有一笔4.70元的支出，点击领取2个支付宝积分。",
                                       "posted_at_ms": ms(2026, 10, 23, 23, 26)}).json()
    assert pay["status"] == "created" and float(pay["amount"]) == 4.7 and pay["payee"] == ""
    # the popup's pick lands on the transaction; the bank SMS then merges in with the payee, category kept
    tid = pay["transaction"]["id"]
    assert client.put(f"/transactions/{tid}", json={"category_id": cats["购物"], "needs_review": False}).status_code == 200
    sms = _sms(client, "【建设银行】您账户1234于10月23日23:26向支付宝-张三支出4.7元,可用余额900元。", 23, 26)
    assert sms["status"] == "merged" and sms["transaction"]["id"] == tid
    assert sms.get("amount") is None                      # an SMS never asks for a popup
    assert client.get("/transactions").json()[0]["category_id"] == cats["购物"]
    # the same notice posted again is a duplicate: no second popup
    again = client.post("/ingest", json={"source": "com.eg.android.AlipayGphone", "title": "交易提醒",
                                         "text": "你有一笔4.70元的支出，点击领取2个支付宝积分。",
                                         "posted_at_ms": ms(2026, 10, 23, 23, 26)}).json()
    assert again["status"] == "duplicate" and again.get("amount") is None
    # income / refunds never pop
    ref = client.post("/ingest", json={"source": "com.eg.android.AlipayGphone", "title": "退款提醒",
                                       "text": "你收到一笔4.70元退款，点此查看账单详情！",
                                       "posted_at_ms": ms(2026, 10, 23, 23, 40)}).json()
    assert ref.get("amount") is None


def test_two_phones_get_the_same_alipay_notice_one_payment_one_popup(client):
    # both phones are signed in to the same ledger and receive their own, differently worded copy of the notice
    first = client.post("/ingest", json={"source": "com.eg.android.AlipayGphone", "title": "交易提醒",
                                         "text": "你有一笔3.40元的支出，点击领取2个支付宝积分。", "posted_at_ms": ms(2026, 10, 24, 0, 30)}).json()
    second = client.post("/ingest", json={"source": "com.eg.android.AlipayGphone", "title": "交易提醒",
                                          "text": "你有一笔3.40元的支出，点此查看详情。", "posted_at_ms": ms(2026, 10, 24, 0, 31)}).json()
    assert first["status"] == "created" and float(first["amount"]) == 3.4
    assert second["status"] == "duplicate" and second.get("amount") is None          # no second popup
    assert second["transaction"]["id"] == first["transaction"]["id"]
    sms = _sms(client, "【建设银行】您账户1234于10月24日00:30向支付宝-某日用百货支出3.4元,可用余额900元。", 0, 31, day=24)
    assert sms["status"] == "merged"
    assert len(client.get("/transactions").json()) == 1
    # a real second purchase of the same amount minutes later is its own payment
    later = client.post("/ingest", json={"source": "com.eg.android.AlipayGphone", "title": "交易提醒",
                                         "text": "你有一笔3.40元的支出，点此查看详情。", "posted_at_ms": ms(2026, 10, 24, 0, 40)}).json()
    assert later["status"] == "created" and float(later["amount"]) == 3.4


def _ali(client, text, h, m, s=0, device=None, key=None, day=24):
    body = {"source": "com.eg.android.AlipayGphone", "title": "交易提醒", "text": text,
            "posted_at_ms": ms(2026, 10, day, h, m) + s * 1000}
    if device:
        body.update(device=device, notif_key=key)
    return client.post("/ingest", json=body).json()


def test_same_shop_same_amount_twice_from_one_phone_is_two_payments(client):
    # the real case: her second ¥3.50 order 2.5 minutes after the first, word-for-word the same notice; the old
    # "same text within 10 minutes = re-post" rule swallowed it and her phone showed no popup
    t = "你有一笔3.50元的支出，点击领取2个支付宝积分。"
    first = _ali(client, t, 0, 48, 19, device="her", key="0|alipay|-29968464")
    mine = _ali(client, "你有一笔3.50元的支出，点此查看详情。", 0, 48, 34, device="his", key="0|alipay|-1001")
    second = _ali(client, t, 0, 50, 46, device="her", key="0|alipay|-29968465")
    assert first["status"] == "created" and float(first["amount"]) == 3.5
    assert mine["status"] == "duplicate" and mine.get("amount") is None                   # his copy: no second popup
    assert second["status"] == "created" and float(second["amount"]) == 3.5               # a new payment: popup
    assert second["transaction"]["id"] != first["transaction"]["id"]
    his2 = _ali(client, "你有一笔3.50元的支出，点此查看详情。", 0, 51, 2, device="his", key="0|alipay|-1002")
    assert his2["status"] == "duplicate" and his2["transaction"]["id"] == second["transaction"]["id"]
    _sms(client, "【建设银行】您账户1234于10月24日00:48向支付宝-淘宝-某店支出3.5元,可用余额900元。", 0, 48, day=24)
    _sms(client, "【建设银行】您账户1234于10月24日00:50向支付宝-淘宝-某店支出3.5元,可用余额896.5元。", 0, 51, day=24)
    assert len(client.get("/transactions").json()) == 2


def test_the_same_notification_reposted_or_reread_is_a_duplicate(client):
    first = _ali(client, "你有一笔9.90元的支出，点此查看详情。", 1, 0, 0, device="her", key="0|alipay|-7")
    # the shade is read again after the listener reconnects, minutes later, same Android key
    again = _ali(client, "你有一笔9.90元的支出，点此查看详情。", 1, 3, 0, device="her", key="0|alipay|-7")
    assert first["status"] == "created" and again["status"] == "duplicate" and again.get("amount") is None
    assert len(client.get("/transactions").json()) == 1


def test_an_old_notice_reread_after_the_app_update_is_still_a_duplicate(client):
    # recorded by the old app (no device id), then re-read from the shade by the new one after an update
    old = _ali(client, "你在拼多多平台商户有一笔22.80元的免密/自动扣款支付，点击领取3个支付宝积分。", 19, 45, 18, day=23)
    again = _ali(client, "你在拼多多平台商户有一笔22.80元的免密/自动扣款支付，点击领取3个支付宝积分。", 19, 45, 18,
                 device="her", key="0|alipay|-29968460", day=23)
    assert old["status"] == "created" and again["status"] == "duplicate" and again.get("amount") is None
    assert len(client.get("/transactions").json()) == 1


def test_both_phones_copy_of_one_refund_is_one_refund(client):
    _ali(client, "你有一笔3.40元的支出，点此查看详情。", 0, 30, 59, device="her", key="p1")
    a = client.post("/ingest", json={"source": "com.eg.android.AlipayGphone", "title": "退款提醒", "text": "你收到一笔3.40元退款，点此查看账单详情！",
                                     "posted_at_ms": ms(2026, 10, 24, 1, 16) + 19000, "device": "his", "notif_key": "r1"}).json()
    b = client.post("/ingest", json={"source": "com.eg.android.AlipayGphone", "title": "退款提醒", "text": "你收到一笔3.40元退款，点此查看账单详情！",
                                     "posted_at_ms": ms(2026, 10, 24, 1, 16) + 19000, "device": "her", "notif_key": "r2"}).json()
    assert a["status"] == "created" and b["status"] == "duplicate"
    assert len(client.get("/transactions").json()) == 2       # the purchase and one refund


def test_the_sms_apps_reused_notification_key_never_swallows_the_next_sms(client):
    # the real 10-24 case: the SMS app posts every message under one key; each bank SMS arrives twice (receiver +
    # SMS-app notification), and the second copy of the refund became a second refund, while later SMS copies
    # were pinned to that wrong record
    def sms(text, h, m, s, key=None):
        body = {"source": "com.android.mms", "title": "建设银行", "text": text, "posted_at_ms": ms(2026, 10, 24, h, m) + s * 1000, "device": "his"}
        if key:
            body["notif_key"] = key
        return client.post("/ingest", json=body).json()
    r1 = sms("【建设银行】支付宝-某店于10月24日17:02向您账户1234消费退货存入10.9元,可用余额900元。", 17, 2, 53)
    r2 = sms("【建设银行】支付宝-某店于10月24日17:02向您账户1234消费退货存入10.9元,可用余额900元。", 17, 2, 54, key="0|com.android.mms|3120|null|1001")
    assert r1["status"] == "created" and r2["status"] == "duplicate"
    p1 = sms("【建设银行】您账户1234于10月24日20:16向某餐饮支出82元,可用余额818元。", 20, 16, 31)
    p2 = sms("【建设银行】您账户1234于10月24日20:16向某餐饮支出82元,可用余额818元。", 20, 16, 32, key="0|com.android.mms|3120|null|1001")
    assert p1["status"] == "created" and p2["status"] == "duplicate" and p2["transaction"]["id"] == p1["transaction"]["id"]
    assert len(client.get("/transactions").json()) == 2


def test_a_coupon_ad_is_not_a_payment(client):
    r = client.post("/ingest", json={"source": "com.eg.android.AlipayGphone", "title": "支付宝卡包",
                                     "text": "别让优惠溜走！你的淘宝闪购满29减8元券今晚失效。", "posted_at_ms": ms(2026, 10, 24, 20, 9)}).json()
    assert r["status"] in ("ignored", "failed") and r.get("transaction") is None
    # a real payment notice with a reward plug still counts
    ok = client.post("/ingest", json={"source": "com.eg.android.AlipayGphone", "title": "交易提醒",
                                      "text": "你有一笔39.90元的支出，领立减1.08元权益。", "posted_at_ms": ms(2026, 10, 24, 20, 10)}).json()
    assert ok["status"] == "created"


def test_family_card_payment_pops_on_the_payers_phone_not_the_card_owners(client):
    # the real 10-25 13:44 case: the wife pays with the card the user gave her. The user's phone is told "使用你赠送的
    # 亲情卡消费" and files the record in under a second; her own phone's notice is the later, second copy - and the
    # one in front of the receipt, so it is the one that must get the popup
    def post(title, text, s, device, key):
        return client.post("/ingest", json={"source": "com.eg.android.AlipayGphone", "title": title, "text": text,
                                            "posted_at_ms": ms(2026, 10, 25, 13, 44) + s * 1000, "device": device, "notif_key": key}).json()
    marker = post("你的亲情卡剩余800.00元", "M***Y（**怡）使用你赠送的亲情卡消费21.90元", 41, "his", "k1")
    his = post("交易提醒", "你有一笔21.90元的支出，点此查看详情。", 41, "his", "k2")
    hers = post("交易提醒", "你有一笔21.90元的支出，点击领取3个支付宝积分。", 41, "her", "k3")
    assert marker["status"] == "created" and his["status"] == "merged"
    assert hers["status"] == "duplicate" and float(hers["amount"]) == 21.9 and hers["transaction"]["id"] == marker["transaction"]["id"]
    # only once: the same notice read again does not pop again
    again = post("交易提醒", "你有一笔21.90元的支出，点击领取3个支付宝积分。", 41, "her", "k3")
    assert again["status"] == "duplicate" and again.get("amount") is None
    # an ordinary (not family-card) duplicate still never pops
    a = post("交易提醒", "你有一笔5.00元的支出，点此查看详情。", 55, "his", "k5")
    b = post("交易提醒", "你有一笔5.00元的支出，点击领取2个支付宝积分。", 56, "her", "k6")
    assert a["status"] == "created" and b["status"] == "duplicate" and b.get("amount") is None


def test_a_refund_follows_when_its_purchase_is_refiled(client):
    cats = {c["name"]: c["id"] for c in client.get("/categories").json()}
    buy = _sms(client, "【建设银行】您账户1234于10月24日10:00向支付宝-某某杂货铺支出35.13元,可用余额900元。", 10, 0, day=24)["transaction"]
    ref = _sms(client, "【建设银行】支付宝-某某杂货铺于10月24日17:00向您账户1234消费退货存入35.13元,可用余额935元。", 17, 0, day=24)["transaction"]
    assert ref["refund_of_id"] == buy["id"] and ref["category_id"] == buy["category_id"]
    old = buy["category_id"]
    # the purchase is re-filed: the refund must not stay behind in the old category
    client.put(f"/transactions/{buy['id']}", json={"category_id": cats["教育"]})
    by_id = {t["id"]: t for t in client.get("/transactions").json()}
    assert by_id[buy["id"]]["category_id"] == cats["教育"] != old
    assert by_id[ref["id"]]["category_id"] == cats["教育"]
    # a later purchase of the same shop is re-filed by the learned rule, and so is its own refund
    buy2 = _sms(client, "【建设银行】您账户1234于10月25日10:00向支付宝-某某杂货铺支出20元,可用余额915元。", 10, 0, day=25)["transaction"]
    ref2 = _sms(client, "【建设银行】支付宝-某某杂货铺于10月25日17:00向您账户1234消费退货存入20元,可用余额935元。", 17, 0, day=25)["transaction"]
    assert ref2["refund_of_id"] == buy2["id"]
    client.put(f"/transactions/{buy['id']}", json={"category_id": cats["娱乐"]})
    by_id = {t["id"]: t for t in client.get("/transactions").json()}
    assert by_id[ref["id"]]["category_id"] == cats["娱乐"]
    assert by_id[ref2["id"]]["category_id"] == by_id[buy2["id"]]["category_id"]
    # editing the refund itself changes nothing else
    client.put(f"/transactions/{ref['id']}", json={"note": "退货"})
    by_id = {t["id"]: t for t in client.get("/transactions").json()}
    assert by_id[buy["id"]]["category_id"] == cats["娱乐"] and by_id[ref["id"]]["category_id"] == cats["娱乐"]


def test_a_daily_total_notice_is_not_a_payment(client):
    r = client.post("/ingest", json={"source": "com.eg.android.AlipayGphone", "title": "银行卡支出提醒",
                                     "text": "昨日卡账单已出，其中支付宝交易共计73.38元", "posted_at_ms": ms(2026, 10, 25, 12, 12)}).json()
    assert r.get("transaction") is None and r.get("amount") is None
    assert client.get("/transactions").json() == []


def test_my_car_has_the_car_pages_kinds_as_subs(client):
    cats = {c["name"]: c for c in client.get("/categories").json()}
    assert "停车" in (cats["我的车"]["subs"] or []) and "加油" in cats["我的车"]["subs"]
    r = _sms(client, "【建设银行】您账户1234于10月24日08:00向中国石化加油站支出300元,可用余额600元。", 8, 0, day=24)
    t = r["transaction"]
    assert t["category_id"] == cats["我的车"]["id"] and t["sub"] == "加油"
    # picking 停车 in the popup also files it under 停车 on the 用车 page
    w = _sms(client, "【建设银行】您账户1234于10月24日20:41向微信支付-智慧城市合作商户支出6元,可用余额594元。", 20, 41, day=24)
    put = client.put(f"/transactions/{w['transaction']['id']}", json={"category_id": cats["我的车"]["id"], "sub": "停车"}).json()
    assert put["sub"] == "停车" and put["car_bucket"] == "parking"


def test_refund_finds_the_purchase_named_after_the_payment_page(client):
    # the real 10-24 case: the purchase got its name from Alipay's payment page ("艾享**店"), the bank SMS and the
    # refund name the company behind the shop; another same-amount purchase is still open, so the amount alone
    # could not decide
    other = _sms(client, "【建设银行】您账户1234于10月21日00:24向支付宝-拼多多平台商户支出10.9元,可用余额900元。", 0, 24, day=21)
    client.post("/ingest", json={"source": "com.eg.android.AlipayGphone", "title": "交易提醒", "text": "你有一笔10.90元的支出，点此查看详情。",
                                 "posted_at_ms": ms(2026, 10, 23, 12, 27)})
    page = client.post("/ingest", json={"source": "screen:alipay", "title": "", "text": "艾享**店\n支出10.9元\n自动扣款成功",
                                        "posted_at_ms": ms(2026, 10, 23, 12, 27)}).json()
    assert page["status"] == "applied"
    buy = _sms(client, "【建设银行】您账户1234于10月23日12:27向支付宝-天猫-上海某某健康管理有限公司支出10.9元,可用余额889.1元。", 12, 27, day=23)
    assert buy["status"] == "merged" and "艾享" in buy["transaction"]["merchant"]
    ref = _sms(client, "【建设银行】支付宝-上海某某健康管理有限公司于10月24日17:02向您账户1234消费退货存入10.9元,可用余额900元。", 17, 2, day=24)
    assert ref["transaction"]["refund_of_id"] == buy["transaction"]["id"] != other["transaction"]["id"]


def test_other_phones_copy_first_then_own(client):
    a = _ali(client, "你有一笔12.00元的支出，点此查看详情。", 2, 0, 0, device="his", key="k1")
    b = _ali(client, "你有一笔12.00元的支出，点击领取2个支付宝积分。", 2, 0, 20, device="her", key="k2")
    assert a["status"] == "created" and b["status"] == "duplicate"
    assert len(client.get("/transactions").json()) == 1


def test_wechat_payment_notice_carries_a_learned_suggestion(client):
    cats = {c["name"]: c["id"] for c in client.get("/categories").json()}
    first = client.post("/ingest", json={"source": "com.tencent.mm", "title": "微信支付",
                                         "text": "微信支付: 已支付¥12.00 向老王面馆付款", "posted_at_ms": ms(2026, 10, 23, 12, 0)}).json()
    assert first["status"] == "created" and float(first["amount"]) == 12
    assert client.put(f"/transactions/{first['transaction']['id']}", json={"category_id": cats["餐饮"]}).status_code == 200
    nxt = client.post("/ingest", json={"source": "com.tencent.mm", "title": "微信支付",
                                       "text": "微信支付: 已支付¥15.00 向老王面馆付款", "posted_at_ms": ms(2026, 10, 24, 12, 0)}).json()
    assert float(nxt["amount"]) == 15 and nxt["suggested_category_id"] == cats["餐饮"]


def test_reward_cta_text_does_not_hijack_the_category(client):
    cats = {c["name"]: c["id"] for c in client.get("/categories").json()}
    # the exact bug the user hit: a generic Alipay wallet notice whose reward plug happens to contain a category
    # keyword ("流量" -> 通讯) creates the record; the payment-page popup (screen:alipay) then names the shop from
    # a short, masked payee before the bank SMS (which carries the real, specific merchant) arrives - none of
    # that should let "流量红包" decide the category instead of "天猫"
    pay = client.post("/ingest", json={"source": "com.eg.android.AlipayGphone", "title": "交易提醒",
                                       "text": "你有一笔10.90元的支出，点击领取2元流量红包。",
                                       "posted_at_ms": ms(2026, 10, 23, 12, 8)}).json()
    assert pay["status"] == "created"
    page = client.post("/ingest", json={"source": "screen:alipay", "title": "",
                                        "text": "艾享**店\n支出10.9元\n自动扣款成功", "posted_at_ms": ms(2026, 10, 23, 12, 8)}).json()
    assert page["status"] == "applied"
    sms = _sms(client, "【建设银行】您账户8714于10月23日12:08向支付宝-天猫-上海玖和健康管理有限公司支出10.9元,可用余额900元。", 12, 8)
    assert sms["status"] == "merged"
    t = client.get("/transactions").json()[0]
    assert t["category_id"] == cats["购物"] and t["needs_review"] is False
    # the refund side (also seen in the real data) only inherits the purchase's category correctly once the
    # purchase itself is no longer mis-filed - same fix, no separate change needed
    ref = client.post("/ingest", json={"source": "com.eg.android.AlipayGphone", "title": "退款提醒",
                                       "text": "你收到一笔10.90元退款，点此查看账单详情！",
                                       "posted_at_ms": ms(2026, 10, 23, 12, 9)}).json()
    _sms(client, "【建设银行】支付宝-上海玖和健康管理有限公司于10月23日12:09向您账户8714消费退货存入10.9元,可用余额900元。", 12, 9)
    refund = client.get("/transactions").json()[0]
    assert refund["refund_of_id"] == t["id"] and refund["category_id"] == cats["购物"]


def test_transfer_between_own_cards_is_not_spending(client):
    _sms(client, "【交通银行】您尾号5678的储蓄卡于10月6日23:30转出人民币0.01元。", 23, 30)
    r = _sms(client, "【建设银行】您账户1234于10月6日23:31收入0.01元,可用余额3750.00元。", 23, 31)
    assert r["transaction"]["is_transfer"] is True
    s = client.get("/transactions/summary/monthly", params={"year": 2026, "month": 10}).json()
    assert float(s["total_expense"]) == 0.0 and float(s["total_income"]) == 0.0


def test_refund_arriving_before_its_payment_still_pairs(client):
    ref = client.post("/ingest", json={"source": "com.eg.android.AlipayGphone", "title": "退款提醒",
                                       "text": "你收到一笔39.90元退款，点此查看账单详情！",
                                       "posted_at_ms": ms(2026, 10, 6, 23, 40)}).json()
    assert ref["transaction"]["refund_of_id"] is None
    client.post("/ingest", json={"source": "com.eg.android.AlipayGphone", "title": "交易提醒",
                                 "text": "你有一笔39.90元的支出，领立减1.08元权益。",
                                 "posted_at_ms": ms(2026, 10, 6, 23, 20)})
    s = client.get("/transactions/summary/monthly", params={"year": 2026, "month": 10}).json()
    assert float(s["total_expense"]) == 0.0 and float(s["total_income"]) == 0.0


REAL = {
    "wx":  "【建设银行】您账户1234于9月27日13:54向微信支付-某烧烤店支出145元,可用余额1000.00元。",
    "ali": "【建设银行】您账户1234于9月28日08:21向支付宝-饿了么/上海拉扎斯信息科技有限公司支出16元,可用余额4462.73元。",
    "ext": "【建设银行】您账户1234于9月29日12:15向支付宝外部商户-某小吃店支出10.3元,可用余额3869.73元。",
    "card": "【建设银行】您账户1234于9月28日09:58向易宝支付-浦发银行信用卡还款支出487元,可用余额3975.73元。",
    "refund": "【建设银行】京东支付-京东商城业务于9月30日15:26向您账户1234消费退货存入2979.88元,可用余额6555.14元。",
    "selfin": "【建设银行】张三于10月6日23:35向您账户1234存入0.01元,可用余额800.02元。附言：转账。",
    "bocom": "【交通银行】贵账户*5678于2026年10月06日23:35在上海市分行跨行转账转出资金0.01元，现余额12345.67元，对方户名：张三，附言：转账。",
    "promo": "【哈啰顺风车】国庆订单爆发，您的高档车单均收入更高！新车主权益升级，最高得178元👉 a.c3x.me/eHmoqm 拒收请回复R",
}


def _p(k, y=2026, mo=10, d=6):
    return parse_message("sms", "x", REAL[k], datetime(y, mo, d, 12, 0))


def test_real_ccb_variants():
    p = _p("wx", mo=9, d=27);  assert (str(p.amount), p.merchant, p.tx_type) == ("145", "微信支付-某烧烤店", "expense")
    p = _p("ali", mo=9, d=28); assert p.merchant.startswith("支付宝-饿了么") and str(p.amount) == "16"
    p = _p("ext", mo=9, d=29); assert p.merchant.startswith("支付宝外部商户-某小吃") and str(p.amount) == "10.3"
    p = _p("card", mo=9, d=28); assert p.is_transfer and str(p.amount) == "487"
    p = _p("refund", mo=9, d=30)
    assert p.tx_type == "income" and p.is_refund and str(p.amount) == "2979.88" and p.merchant == "京东支付-京东商城业务"
    assert str(p.balance) == "6555.14" and p.account_hint == "建设银行1234"
    p = _p("selfin")
    assert p.tx_type == "income" and p.merchant == "张三" and str(p.amount) == "0.01" and not p.is_refund


def test_real_bocom_sms():
    p = _p("bocom")
    assert p.tx_type == "expense" and str(p.amount) == "0.01"
    assert p.account_hint == "交通银行5678" and str(p.balance) == "12345.67"
    assert p.merchant == "张三"


def test_promo_sms_is_never_a_transaction():
    assert _p("promo") is None


def test_real_self_transfer_and_card_repayment_do_not_count(client):
    _sms(client, REAL["bocom"], 23, 35)
    r = _sms(client, REAL["selfin"], 23, 35)
    assert r["transaction"]["is_transfer"] is True
    r = _sms(client, REAL["card"], 9, 58, day=6)
    assert r["transaction"]["is_transfer"] is True
    s = client.get("/transactions/summary/monthly", params={"year": 2026, "month": 10}).json()
    assert float(s["total_expense"]) == 0.0 and float(s["total_income"]) == 0.0


def test_payday_cycle_summary_and_salary_category(client):
    r = client.put("/auth/ledger-settings", json={"cycle_start_day": 20}).json()
    assert r["cycle_start_day"] == 20
    sal = _sms(client, "【建设银行】您账户1234于9月20日09:19存入10674.84元,可用余额16686.56元。附言：工资。", 9, 19, day=19)
    cats = {c["id"]: c["name"] for c in client.get("/categories").json()}
    assert cats[sal["transaction"]["category_id"]] == "工资"
    assert sal["transaction"]["needs_review"] is True   # no prior salary to compare against yet
    _sms(client, "【建设银行】您账户1234于10月6日12:00向美团外卖-老王面馆支出25元,可用余额900元。", 12, 0)
    s = client.get("/transactions/summary/monthly", params={"year": 2026, "month": 9}).json()
    assert float(s["total_income"]) == 10674.84 and float(s["total_expense"]) == 25.0
    assert s["period_start"] == "2026-09-20" and s["period_end"] == "2026-10-19"
    s2 = client.get("/transactions/summary/monthly", params={"year": 2026, "month": 10}).json()
    assert float(s2["total_income"]) == 0.0 and float(s2["total_expense"]) == 0.0


def test_unnamed_salary_skips_review_once_recent_pay_establishes_the_range(client):
    # the bank SMS never names the employer, so the first payday has nothing to compare against
    first = _sms(client, "【建设银行】您账户1234于8月20日09:19存入10500.00元,可用余额20000元。附言：工资。", 9, 19, day=1)
    assert first["transaction"]["needs_review"] is True
    # a second, similar deposit in range of the first: confident enough to skip the manual confirm
    second = _sms(client, "【建设银行】您账户1234于9月20日09:19存入10600.00元,可用余额30000元。附言：工资。", 9, 19, day=2)
    assert second["transaction"]["needs_review"] is False
    third = _sms(client, "【建设银行】您账户1234于10月20日09:19存入10550.00元,可用余额40000元。附言：工资。", 9, 19, day=20)
    assert third["transaction"]["needs_review"] is False
    # wildly off from recent pay (e.g. a year-end bonus, or an unrelated deposit that happens to say "工资"
    # in its memo): still flagged so the user checks it
    odd = _sms(client, "【建设银行】您账户1234于11月5日09:19存入50000.00元,可用余额90000元。附言：工资。", 9, 19, day=21)
    assert odd["transaction"]["needs_review"] is True


def test_long_digit_runs_are_masked_before_storage(client):
    t = "【建设银行】您账户1234于7月1日12:19存入1800元,可用余额7145.35元。附言：电子退库(纳税人编码=123455678012345678)。"
    r = _sms(client, t, 12, 19, day=1)
    assert "123455678012345678" not in (r["transaction"]["raw_text"] or "")
    ev = client.get("/ingest/failed").json()
    assert all("123455678012345678" not in (e["text"] or "") for e in ev)


def test_money_from_the_holders_own_name_is_a_transfer(client):
    client.put("/auth/ledger-settings", json={"owner_names": "张三"})
    r = _sms(client, "【建设银行】张三于6月26日20:20向您账户1234存入15000元,可用余额18360.51元。附言：电子汇入。", 20, 20, day=26)
    assert r["transaction"]["is_transfer"] is True and r["transaction"]["needs_review"] is False


def test_filters_paging_and_search(client):
    for i in range(12):
        _sms(client, f"【建设银行】您账户1234于10月6日{10 + i // 6}:{(i % 6) * 9 + 1:02d}向美团外卖-老王面馆{i}支出{10 + i}元,可用余额900元。", 10 + i // 6, (i % 6) * 9 + 1)
    _sms(client, "【建设银行】您账户1234于10月5日09:00向京东商城支出99元,可用余额800元。", 9, 0, day=5)
    allr = client.get("/transactions", params={"limit": 50}).json()
    assert len(allr) == 13
    page1 = client.get("/transactions", params={"limit": 5, "offset": 0}).json()
    page2 = client.get("/transactions", params={"limit": 5, "offset": 5}).json()
    assert len(page1) == 5 and len(page2) == 5 and not ({t["id"] for t in page1} & {t["id"] for t in page2})
    cats = {c["name"]: c["id"] for c in client.get("/categories").json()}
    food = client.get("/transactions", params={"category_id": cats["餐饮"]}).json()
    assert len(food) == 12
    assert len(client.get("/transactions", params={"q": "京东"}).json()) == 1
    assert len(client.get("/transactions", params={"date_from": "2026-10-06", "date_to": "2026-10-06"}).json()) == 12
    assert len(client.get("/transactions", params={"tx_type": "income"}).json()) == 0


def test_unknown_merchants_get_a_category_not_none(client):
    r = _sms(client, "【建设银行】您账户1234于10月6日12:00向支付宝外部商户-金源泉信息技术支出11元,可用余额900元。", 12, 0)
    cats = {c["id"]: c["name"] for c in client.get("/categories").json()}
    assert cats[r["transaction"]["category_id"]] == "其他支出" and r["transaction"]["needs_review"] is True
    r = _sms(client, "【建设银行】您账户1234于10月6日13:00向支付宝外部商户-孙鸿艳支出20元,可用余额880元。", 13, 0)
    assert cats[r["transaction"]["category_id"]] == "餐饮" and r["transaction"]["needs_review"] is True


def test_long_press_category_change_fixes_the_whole_merchant(client):
    cats = {c["name"]: c["id"] for c in client.get("/categories").json()}
    ids = []
    for h in (10, 11, 12):
        r = _sms(client, f"【建设银行】您账户1234于10月6日{h}:00向支付宝外部商户-金源泉信息技术支出11元,可用余额900元。", h, 0)
        ids.append(r["transaction"]["id"])
    client.put(f"/transactions/{ids[0]}", json={"category_id": cats["交通/酒店"]})
    for i in ids:
        t = [x for x in client.get("/transactions").json() if x["id"] == i][0]
        assert t["category_id"] == cats["交通/酒店"] and t["needs_review"] is False


def test_refund_inherits_the_category_of_its_purchase(client):
    cats = {c["id"]: c["name"] for c in client.get("/categories").json()}
    p = _sms(client, "【建设银行】您账户1234于10月6日23:07向京东支付-京东商城支出19.9元,可用余额780.06元。", 23, 7)
    r = _sms(client, "【建设银行】京东支付-某自营官方店于10月6日23:26向您账户1234消费退货存入19.9元,可用余额800.00元。", 23, 26)
    assert r["transaction"]["refund_of_id"] == p["transaction"]["id"]
    assert r["transaction"]["category_id"] == p["transaction"]["category_id"] and cats[r["transaction"]["category_id"]] == "购物"


def test_split_refunds_cancel_one_purchase_and_show_refunded_amount(client):
    pay = _sms(client, "【建设银行】您账户1234于8月13日10:00向京东支付-京东商城-某品牌京东自营旗舰店支出3836.39元,可用余额5000元。", 10, 0, day=13)
    r1 = _sms(client, "【建设银行】京东支付-某品牌京东*于8月15日12:00向您账户1234消费退货存入2668.19元,可用余额7668.19元。", 12, 0, day=15)
    r2 = _sms(client, "【建设银行】京东支付-某品牌京东*于8月24日20:31向您账户1234消费退货存入1168.2元,可用余额8836.39元。", 20, 31, day=24)
    assert r1["transaction"]["refund_of_id"] == pay["transaction"]["id"] == r2["transaction"]["refund_of_id"]
    listed = {t["id"]: t for t in client.get("/transactions").json()}
    assert float(listed[pay["transaction"]["id"]]["refunded_amount"]) == 3836.39
    s = client.get("/transactions/summary/monthly", params={"year": 2026, "month": 8}).json()
    assert float(s["total_expense"]) == 0.0


def test_refund_for_a_different_shop_with_other_amount_is_not_attached(client):
    _sms(client, "【建设银行】您账户1234于8月13日10:00向美团外卖-老王面馆支出50元,可用余额900元。", 10, 0, day=13)
    r = _sms(client, "【建设银行】京东支付-韶音京东*于8月15日12:00向您账户1234消费退货存入20元,可用余额920元。", 12, 0, day=15)
    assert r["transaction"]["refund_of_id"] is None and r["transaction"]["needs_review"] is True


def test_refund_reduces_the_period_of_its_purchase_not_its_own(client):
    client.put("/auth/ledger-settings", json={"cycle_start_day": 20})
    _sms(client, "【建设银行】您账户1234于9月23日13:00向京东支付-京东商城-某汽车用品旗舰店支出2979.88元,可用余额5000元。", 13, 0, day=23)
    # refunded after the next payday: September must still end up without that purchase
    r = client.post("/ingest", json={"source": "com.android.mms", "title": "x", "posted_at_ms": ms(2026, 10, 21, 9, 0),
                                     "text": "【建设银行】京东支付-某汽车用品旗舰店于10月21日09:00向您账户1234消费退货存入2979.88元,可用余额8000元。"}).json()
    assert r["transaction"]["refund_of_id"] is not None
    sep = client.get("/transactions/summary/monthly", params={"year": 2026, "month": 9}).json()
    octo = client.get("/transactions/summary/monthly", params={"year": 2026, "month": 10}).json()
    assert float(sep["total_expense"]) == 0.0 and float(octo["total_expense"]) == 0.0 and float(octo["total_income"]) == 0.0


def test_plan_status_and_analysis(client):
    client.put("/auth/ledger-settings", json={"cycle_start_day": 20})
    _sms(client, "【建设银行】您账户1234于9月20日09:19存入10000元,可用余额12000元。附言：工资。", 9, 19, day=19)
    for d, amt in ((21, 100), (22, 300), (23, 50)):
        _sms(client, f"【建设银行】您账户1234于9月{d}日12:00向美团外卖-老王面馆支出{amt}元,可用余额9000元。", 12, 0, day=d)
    client.put("/plan", json={"savings_target": 3000, "fixed_expenses": 2000})
    st = client.get("/plan/status", params={"year": 2026, "month": 9}).json()
    assert float(st["income_basis"]) >= 10000 and float(st["budget"]) == 5000.0     # 10000 - 2000 - 3000
    assert float(st["spent"]) == 450.0 and float(st["remaining"]) == 4550.0 and st["state"] == "on_track"
    a = client.get("/analysis/cycle", params={"year": 2026, "month": 9}).json()
    assert float(a["total_expense"]) == 450.0 and a["categories"][0]["name"] == "餐饮" and a["top_shops"][0]["count"] == 3
    y = client.get("/analysis/year", params={"year": 2026}).json()
    assert float(y["income"]) == 10000.0 and float(y["expense"]) == 450.0 and y["months"]


def test_sorting_for_the_category_drilldown(client):
    for amt, h in ((30, 9), (300, 10), (5, 11)):
        _sms(client, f"【建设银行】您账户1234于10月6日{h}:00向美团外卖-老王面馆支出{amt}元,可用余额900元。", h, 0)
    cats = {c["name"]: c["id"] for c in client.get("/categories").json()}
    q = {"category_id": cats["餐饮"]}
    by = lambda sort: [float(t["amount"]) for t in client.get("/transactions", params={**q, "sort": sort}).json()]
    assert by("amount_desc") == [300.0, 30.0, 5.0] and by("amount_asc") == [5.0, 30.0, 300.0]
    assert by("time_desc") == [5.0, 300.0, 30.0] and by("time_asc") == [30.0, 300.0, 5.0]


def test_daily_report_is_written_by_the_server_and_read_by_the_app(client):
    from app import reports
    from app.database import SessionLocal
    from app.models import Ledger
    _sms(client, "【建设银行】您账户1234于10月6日12:00向美团外卖-老王面馆支出25元,可用余额900元。", 12, 0)
    with SessionLocal() as db:
        row = reports.generate_for(db, db.query(Ledger).first())
        assert row.headline and "本账期已花" in row.headline
    r = client.get("/reports/latest").json()
    assert r["headline"] and isinstance(r["insights"], list) and "plan_state" in r
    assert client.get("/reports/history").json()
    # the scheduled pass makes one only when none exists for today (idempotent)
    made_first = reports.run_due_reports()
    made_again = reports.run_due_reports()
    assert made_again == 0


def test_fixed_items_file_payments_and_reserve_budget(client):
    import json as _json
    client.put("/auth/ledger-settings", json={"cycle_start_day": 20})
    items = [
        {"name": "房租", "monthly": 4900, "tracked": False, "category": "居住", "match_merchants": ["李四"]},
        {"name": "妈妈生活费", "monthly": 1000, "tracked": True, "category": "家人", "match_amount": [1000],
         "match_merchants": ["微信"], "due_day": 20, "tolerance_days": 4},
    ]
    client.put("/plan", json={"savings_target": 2000, "expected_income": 10000, "fixed_items": items})
    cats = {c["id"]: c["name"] for c in client.get("/categories").json()}
    mom = _sms(client, "【建设银行】您账户1234于9月20日19:19向微信转账支出1000元,可用余额900元。", 19, 19, day=20)
    assert cats[mom["transaction"]["category_id"]] == "家人"
    rent = _sms(client, "【建设银行】您账户1234于9月26日10:00向李四跨行转出支出14700元,可用余额900元。", 10, 0, day=26)
    assert cats[rent["transaction"]["category_id"]] == "居住"
    _sms(client, "【建设银行】您账户1234于9月22日12:00向美团外卖-老王面馆支出200元,可用余额700元。", 12, 0, day=22)
    st = client.get("/plan/status", params={"year": 2026, "month": 9}).json()
    # reserve: rent 4900 + mum 1000; free budget = 10000 - 5900 - 2000 = 2100; free spending = only the 200 meal
    assert float(st["fixed_total"]) == 5900.0 and float(st["budget"]) == 2100.0
    assert float(st["spent"]) == 200.0
    by = {i["name"]: i for i in st["fixed_items"]}
    assert by["妈妈生活费"]["state"] == "paid" and by["房租"]["state"] == "paid"


def test_the_sinking_fund_arithmetic():
    from datetime import date
    from app.fixed import cycle_starts_between, pot_amount
    rent = {"monthly": 4900, "pot_cap": 14700}
    # paid on 9-27, cycles start on the 20th: the first full reserve lands on 10-20, then 11-20, 12-20
    assert cycle_starts_between(20, date(2026, 9, 27), date(2026, 10, 19)) == 0
    assert cycle_starts_between(20, date(2026, 9, 27), date(2026, 10, 25)) == 1
    assert cycle_starts_between(20, date(2026, 9, 27), date(2026, 12, 25)) == 3
    assert pot_amount(rent, 20, date(2026, 9, 27), date(2026, 10, 25)) == 4900
    assert pot_amount(rent, 20, date(2026, 9, 27), date(2026, 11, 20)) == 9800
    assert pot_amount(rent, 20, date(2026, 9, 27), date(2026, 12, 20)) == 14700
    assert pot_amount(rent, 20, date(2026, 9, 27), date(2027, 2, 1)) == 14700          # never more than the bill
    assert pot_amount(rent, 20, date(2026, 12, 27), date(2026, 12, 28)) == 0           # paid: starts over
    assert pot_amount(rent, 20, None, date(2026, 10, 25)) == 0                         # no payment on record
    assert pot_amount({"monthly": 4900}, 20, date(2026, 9, 27), date(2026, 10, 25)) == 0   # no pot_cap = no pot
    assert cycle_starts_between(31, date(2026, 1, 31), date(2026, 3, 1)) == 1           # short months: Feb counts on the 28th


def test_rent_sinking_fund_is_taken_out_of_what_is_free(client):
    from datetime import timedelta
    from app.clock import now_local
    client.put("/auth/ledger-settings", json={"cycle_start_day": 20})
    client.put("/plan", json={"savings_target": 2000, "expected_income": 10000, "fixed_items": [
        {"name": "房租", "monthly": 4900, "tracked": True, "category": "居住", "match_amount": [14700], "pot_cap": 14700,
         "paid_until": "2099-12-31"}]})
    client.post("/accounts", json={"name": "工资卡", "kind": "bank", "balance": "50000"})
    ov = client.get("/accounts").json()
    assert ov["earmarked"] == [] and float(ov["free_total"]) == 50000.0           # no rent payment on record yet: no fund
    cats = {c["name"]: c["id"] for c in client.get("/categories").json()}
    paid_on = (now_local() - timedelta(days=100)).isoformat()                     # 100 days always hold 3+ cycle starts
    r = client.post("/transactions", json={"tx_type": "expense", "amount": "14700", "category_id": cats["居住"], "note": "房租", "occurred_at": paid_on})
    assert r.status_code in (200, 201)
    ov = client.get("/accounts").json()
    assert [e["name"] for e in ov["earmarked"]] == ["房租"] and float(ov["earmarked"][0]["amount"]) == 14700.0
    assert float(ov["earmarked_total"]) == 14700.0 and float(ov["free_total"]) == 35300.0 and float(ov["total"]) == 50000.0
    st = client.get("/plan/status").json()
    rent = [i for i in st["fixed_items"] if i["name"] == "房租"][0]
    assert float(rent["pot"]) == 14700.0 and float(rent["pot_cap"]) == 14700.0 and rent["pot_last_paid"] == paid_on[:10]


def test_a_subscription_is_recognised_by_its_sub_category_not_by_shop_or_amount(client):
    cats = {c["name"]: c for c in client.get("/categories").json()}
    assert cats["订阅服务"]["subs"] == ["美国节点", "香港节点", "Claude", "域名"]
    client.put("/plan", json={"savings_target": 1000, "expected_income": 10000, "fixed_items": [
        {"name": "美国节点", "monthly": 138, "tracked": True, "category": "订阅服务", "match_amount": [138], "match_sub": ["美国节点"]},
        {"name": "香港节点", "monthly": 43, "tracked": True, "category": "订阅服务", "match_sub": ["香港节点"]}]})
    st = client.get("/plan/status").json()
    assert {i["name"]: i["state"] for i in st["fixed_items"]} == {"美国节点": "waiting", "香港节点": "waiting"}
    # this month's bill: a company name never seen before, 138.95 instead of 138 - the old amount/shop match missed it
    us = client.post("/transactions", json={"tx_type": "expense", "amount": "138.95", "category_id": cats["订阅服务"]["id"], "note": "成都某某商贸"}).json()
    assert client.get("/plan/status").json()["fixed_items"][0]["state"] == "waiting"          # untagged: still not recognised
    assert client.put(f"/transactions/{us['id']}", json={"sub": "美国节点"}).status_code == 200
    st = client.get("/plan/status").json()
    by = {i["name"]: i for i in st["fixed_items"]}
    assert by["美国节点"]["state"] == "paid" and float(by["美国节点"]["paid"]) == 138.95
    assert by["香港节点"]["state"] == "waiting"                                                # the other node is not tagged
    # the provider's own name does file it by itself
    hk = client.post("/transactions", json={"tx_type": "expense", "amount": "42.06", "category_id": cats["订阅服务"]["id"], "note": "RAZER MERCHANT*"}).json()
    assert hk["sub"] == "香港节点"
    assert {i["name"]: i["state"] for i in client.get("/plan/status").json()["fixed_items"]}["香港节点"] == "paid"
    # 象鲜 (the Meituan grocery company) is groceries, not a restaurant
    from app.subcats import keyword_sub
    assert keyword_sub("餐饮", "美团支付-美团上海象鲜网络科技有限公司", None) == "食材"


def test_a_variable_bill_reserves_what_it_really_cost_not_a_typed_in_guess(client):
    cats = {c["name"]: c["id"] for c in client.get("/categories").json()}
    client.put("/auth/ledger-settings", json={"cycle_start_day": 20})
    client.put("/plan", json={"savings_target": 1000, "expected_income": 10000, "fixed_items": [
        {"name": "海外节点", "monthly": 43, "variable": True, "tracked": True, "category": "订阅服务", "match_sub": ["香港节点"]},
        {"name": "房租", "monthly": 4900, "tracked": False, "category": "居住", "match_amount": [14700]}]})

    def bill(amount, day):
        t = client.post("/transactions", json={"tx_type": "expense", "amount": amount, "category_id": cats["订阅服务"], "occurred_at": day}).json()
        client.put(f"/transactions/{t['id']}", json={"sub": "香港节点"})

    def reserve(year, month):
        by = {i["name"]: i for i in client.get("/plan/status", params={"year": year, "month": month}).json()["fixed_items"]}
        return float(by["海外节点"]["reserve"]), float(by["房租"]["reserve"])

    assert reserve(2026, 9) == (43.0, 4900.0)                       # no history yet: the typed-in figure
    bill("42.06", "2026-09-29T12:00:00")                            # the September cycle (9-20 .. 10-19) really cost 42.06
    assert reserve(2026, 9) == (42.06, 4900.0)                      # paid in the cycle: the real bill, not 43
    assert reserve(2026, 10) == (42.06, 4900.0)                     # October's cycle, bill not in yet: last cycle's real bill
    bill("42.51", "2026-10-29T12:00:00")                            # the exchange rate moved
    assert reserve(2026, 10) == (42.51, 4900.0)                     # ...and October now uses its own
    assert reserve(2026, 11) == (42.51, 4900.0)                     # ...and November starts from it
    # a fixed amount stays fixed whatever is paid
    assert reserve(2026, 8)[1] == 4900.0


def test_plan_status_says_what_the_income_really_is(client):
    cats = {c["name"]: c["id"] for c in client.get("/categories").json()}
    client.put("/auth/ledger-settings", json={"cycle_start_day": 20})
    client.put("/plan", json={"savings_target": 1000})
    st = client.get("/plan/status", params={"year": 2026, "month": 10}).json()
    assert st["income_is_estimate"] is True and st["income_items"] == []            # pay not in yet: only a guess
    for name, amount, day in (("工资", "14374.85", "2026-10-20T09:00:00"), ("公积金", "4000", "2026-10-25T09:00:00")):
        client.post("/transactions", json={"tx_type": "income", "amount": amount, "category_id": cats[name], "note": name, "occurred_at": day})
    st = client.get("/plan/status", params={"year": 2026, "month": 10}).json()
    assert st["income_is_estimate"] is False and float(st["income_basis"]) == 18374.85
    assert [(i["name"], float(i["amount"])) for i in st["income_items"]] == [("工资", 14374.85), ("公积金", 4000.0)]


def test_money_borrowed_from_the_wife_is_a_debt_with_progress(client):
    from datetime import timedelta
    from app.clock import now_local
    client.put("/auth/ledger-settings", json={"family_names": "李梅"})            # the spouse: transfers with her are not income or spending
    today = now_local().replace(hour=15, minute=0, second=0, microsecond=0)

    def day(days_ago):
        t = today - timedelta(days=days_ago)
        return t, f"{t.month}月{t.day}日{t.hour:02d}:{t.minute:02d}"

    def came(amount, balance, days_ago):          # the real wording of a transfer arriving
        t, stamp = day(days_ago)
        return client.post("/ingest", json={"source": "com.android.mms", "title": "建设银行", "posted_at_ms": int(t.replace(tzinfo=CN).timestamp() * 1000),
                                            "text": f"【建设银行】李梅于{stamp}向您账户1234转账存入{amount}元,可用余额{balance}元。"}).json()

    def went(amount, balance, days_ago):
        t, stamp = day(days_ago)
        return client.post("/ingest", json={"source": "com.android.mms", "title": "建设银行", "posted_at_ms": int(t.replace(tzinfo=CN).timestamp() * 1000),
                                            "text": f"【建设银行】您账户1234于{stamp}向李梅转账支出{amount}元,可用余额{balance}元。"}).json()

    went(6500, 900, 200)                                                        # an old gift, before the debt
    assert client.get("/loans").json() == []
    assert client.put("/loans", json={"loans": [{"name": "欠老婆", "who": "李梅", "start": (today - timedelta(days=10)).date().isoformat(), "monthly": 5000}]}).status_code == 200
    a, b = came(30000, 30900, 9), came(30000, 60900, 9)
    assert a["transaction"]["is_transfer"] is True and b["transaction"]["is_transfer"] is True      # not income
    st = client.get("/loans").json()[0]
    assert float(st["borrowed"]) == 60000.0 and float(st["repaid"]) == 0.0 and float(st["remaining"]) == 60000.0 and st["percent"] == 0.0
    assert st["months_left"] == 12 and st["payoff"]
    went(5000, 55900, 2)
    st = client.get("/loans").json()[0]
    assert float(st["repaid"]) == 5000.0 and float(st["remaining"]) == 55000.0 and st["percent"] == 8.3
    assert st["last_repaid"] and len(st["recent"]) == 3 and st["months_left"] == 11          # 55000 at 5000 a month
    # the old 6500 gift is not counted as a repayment
    acc = client.get("/accounts").json()
    assert [d["who"] for d in acc["liabilities"]] == ["李梅"] and float(acc["liabilities_total"]) == 55000.0
    assert float(acc["net_total"]) == float(acc["total"]) - 55000.0
    assert client.put("/loans", json={"loans": [{"name": "x"}]}).status_code == 400


def test_a_one_off_big_expense_is_left_out_of_the_everyday_budget_and_the_car_page(client):
    cats = {c["name"]: c["id"] for c in client.get("/categories").json()}
    client.put("/auth/ledger-settings", json={"cycle_start_day": 20})
    client.put("/plan", json={"savings_target": 1000, "expected_income": 10000})
    base = client.get("/plan/status").json()
    plate = client.post("/transactions", json={"tx_type": "expense", "amount": "93020", "category_id": cats["我的车"], "note": "沪牌"}).json()
    client.post("/transactions", json={"tx_type": "expense", "amount": "200", "category_id": cats["餐饮"], "note": "午饭"})
    st = client.get("/plan/status").json()
    assert float(st["spent"]) == 93220.0 and st["state"] == "over"                       # untagged: wrecks the cycle
    r = client.put(f"/transactions/{plate['id']}", json={"is_one_off": True}).json()
    assert r["is_one_off"] is True and r["category_id"] == cats["我的车"]
    st = client.get("/plan/status").json()
    assert float(st["spent"]) == 200.0 and float(st["one_off_total"]) == 93020.0 and st["state"] == "on_track"
    assert float(st["spent_total"]) == 93220.0 and float(st["budget"]) == float(base["budget"])      # still real money, budget untouched
    car = client.get("/analysis/car").json()
    assert sum(float(b["total"]) for b in car["buckets"]) == 0.0                                  # not a running cost


def test_the_monthly_repayment_is_a_commitment_in_the_plan_and_can_be_changed(client):
    from datetime import timedelta
    from app.clock import now_local
    client.put("/auth/ledger-settings", json={"family_names": "李梅", "cycle_start_day": 20})
    client.put("/plan", json={"savings_target": 1000, "expected_income": 20000})
    today = now_local()
    client.put("/loans", json={"loans": [{"name": "欠老婆", "who": "李梅", "start": (today - timedelta(days=15)).date().isoformat()}]})
    t = today - timedelta(days=12)
    client.post("/ingest", json={"source": "com.android.mms", "title": "建设银行", "posted_at_ms": int(t.replace(tzinfo=CN).timestamp() * 1000),
                                 "text": f"【建设银行】李梅于{t.month}月{t.day}日{t.hour:02d}:{t.minute:02d}向您账户1234转账存入60000元,可用余额60900元。"})
    def rows():
        st = client.get("/plan/status").json()
        return st, {i["name"]: i for i in st["fixed_items"]}
    st, by = rows()
    assert "老婆" not in by and float(st["fixed_total"]) == 0.0                         # no monthly amount yet: nothing reserved
    assert float(client.put("/loans/monthly", json={"who": "李梅", "monthly": 5000}).json()[0]["monthly"]) == 5000.0
    st, by = rows()
    assert float(by["老婆"]["reserve"]) == 5000.0 and by["老婆"]["state"] == "waiting" and float(st["fixed_total"]) == 5000.0
    assert float(st["budget"]) == 20000 - 5000 - 1000                                             # reserved before anything is free
    t = today - timedelta(hours=1)
    client.post("/ingest", json={"source": "com.android.mms", "title": "建设银行", "posted_at_ms": int(t.replace(tzinfo=CN).timestamp() * 1000),
                                 "text": f"【建设银行】您账户1234于{t.month}月{t.day}日{t.hour:02d}:{t.minute:02d}向李梅转账支出3000元,可用余额57900元。"})
    st, by = rows()
    assert float(by["老婆"]["paid"]) == 3000.0 and by["老婆"]["state"] == "paid" and "3000" in by["老婆"]["paid_note"]
    assert float(st["spent"]) == 0.0                                                              # a repayment is not spending
    loan = client.get("/loans").json()[0]
    assert float(loan["repaid_this_cycle"]) == 3000.0 and float(loan["remaining"]) == 57000.0
    assert client.put("/loans/monthly", json={"who": "李梅", "monthly": None}).json()[0]["monthly"] is None
    assert "老婆" not in rows()[1]                                                       # cleared again
    assert client.put("/loans/monthly", json={"who": "路人", "monthly": 1}).status_code == 404


def test_heavy_early_spending_does_not_falsely_flag_at_risk(client):
    # two days into a 31-day cycle, spending fast enough that naive extrapolation would blow the budget - but the
    # actual money spent so far is still well under it, so the state must stay on_track, not a scary early guess
    client.put("/auth/ledger-settings", json={"cycle_start_day": 20})
    client.put("/plan", json={"savings_target": 11000, "expected_income": 14000})   # budget = 3000, well under the naive pace
    _sms(client, "【建设银行】您账户1234于10月21日12:00向京东商城支出370元,可用余额9000元。", 12, 0, day=21)
    st = client.get("/plan/status", params={"year": 2026, "month": 10}).json()
    assert float(st["spent"]) == 370.0 and float(st["spent"]) < float(st["budget"])
    assert float(st["projected_spend"]) > float(st["budget"])      # the naive extrapolation really would look scary
    assert st["state"] == "on_track"                               # but the state no longer reacts to it


def test_treat_budget_is_a_separate_hand_tagged_allowance(client):
    client.put("/auth/ledger-settings", json={"cycle_start_day": 20})
    p = client.put("/plan", json={"savings_target": 1000, "expected_income": 10000, "treat_budget": 300}).json()
    assert float(p["treat_budget"]) == 300.0
    burger = _sms(client, "【建设银行】您账户1234于9月23日12:00向魏斯理支出80元,可用余额900元。", 12, 0, day=23)
    _sms(client, "【建设银行】您账户1234于9月24日12:00向超市支出50元,可用余额850元。", 12, 0, day=24)      # not tagged, doesn't touch the treat budget
    st = client.get("/plan/status", params={"year": 2026, "month": 9}).json()
    assert float(st["treat_spent"]) == 0.0 and float(st["treat_remaining"]) == 300.0   # nothing tagged yet
    client.put(f"/transactions/{burger['transaction']['id']}", json={"is_treat": True})
    st = client.get("/plan/status", params={"year": 2026, "month": 9}).json()
    assert float(st["treat_spent"]) == 80.0 and float(st["treat_remaining"]) == 220.0
    # untag it again
    client.put(f"/transactions/{burger['transaction']['id']}", json={"is_treat": False})
    st = client.get("/plan/status", params={"year": 2026, "month": 9}).json()
    assert float(st["treat_spent"]) == 0.0 and float(st["treat_remaining"]) == 300.0


def test_unknown_fixed_item_uses_the_latest_cycle_not_an_average(client):
    client.put("/auth/ledger-settings", json={"cycle_start_day": 20})
    client.put("/plan", json={"savings_target": 1000, "expected_income": 10000, "fixed_items": [
        {"name": "水电燃气", "monthly": 0, "tracked": True, "category": "居住", "match_text": ["生活缴费"]},
    ]})
    for m, amt in ((7, 100), (8, 200), (9, 900)):
        client.post("/ingest", json={"source": "sms", "title": "x", "posted_at_ms": ms(2026, m, 25, 9, 0),
            "text": f"【建设银行】您账户1234于{m}月25日09:00向微信支付-生活缴费支出{amt}元,可用余额900元。"})
    st = client.get("/plan/status", params={"year": 2026, "month": 10}).json()   # cycle 10/20-11/19 looks back first to 9/20-10/19
    by = {i["name"]: i for i in st["fixed_items"]}
    assert float(by["水电燃气"]["reserve"]) == 900.0   # the most recent cycle (Sep's bill), not the 3-cycle average (400)


def test_fixed_history_lists_past_cycles_oldest_first(client):
    client.put("/auth/ledger-settings", json={"cycle_start_day": 20})
    client.put("/plan", json={"savings_target": 1000, "expected_income": 10000, "fixed_items": [
        {"name": "水电燃气", "monthly": 0, "tracked": True, "category": "居住", "match_text": ["生活缴费"]},
    ]})
    for m, amt in ((7, 100), (8, 200), (9, 900)):
        client.post("/ingest", json={"source": "sms", "title": "x", "posted_at_ms": ms(2026, m, 25, 9, 0),
            "text": f"【建设银行】您账户1234于{m}月25日09:00向微信支付-生活缴费支出{amt}元,可用余额900元。"})
    hist = client.get("/plan/fixed-history", params={"name": "水电燃气", "cycles": 4}).json()
    assert [float(h["amount"]) for h in hist] == [0.0, 100.0, 200.0, 900.0]           # oldest first, June had nothing
    assert client.get("/plan/fixed-history", params={"name": "没有这项"}).status_code == 404


def test_car_and_transport_are_one_category(client):
    names = [c["name"] for c in client.get("/categories").json()]
    assert "交通/酒店" in names and "交通" not in names and "车辆" not in names and "家人" in names


def test_trip_is_counted_but_not_extrapolated(client):
    client.put("/auth/ledger-settings", json={"cycle_start_day": 20})
    client.put("/plan", json={"savings_target": 1000, "expected_income": 10000})
    for h, t in ((9, "中国海油协和石油支出500元"), (12, "微信支付-ETC支出144.88元"), (18, "微信支付-肯德基支出40元")):
        _sms(client, f"【建设银行】您账户1234于9月27日{h}:00向{t},可用余额900元。".replace("支出500元", "支出500元"), h, 0, day=27)
    base = client.get("/plan/status", params={"year": 2026, "month": 9}).json()
    trip = client.post("/trips", json={"name": "中秋去黄山", "start_date": "2026-09-27", "end_date": "2026-09-27"}).json()
    assert trip["count"] == 3 and float(trip["total"]) == 684.88
    after = client.get("/plan/status", params={"year": 2026, "month": 9}).json()
    assert float(after["trip_total"]) == 684.88 and float(after["spent"]) == 0.0
    # money is spent either way
    assert float(after["remaining"]) == float(base["remaining"])
    s = client.get("/transactions/summary/monthly", params={"year": 2026, "month": 9}).json()
    assert float(s["total_expense"]) == 684.88
    a = client.get("/analysis/cycle", params={"year": 2026, "month": 9}).json()
    assert a["trips"][0]["name"] == "中秋去黄山"
    client.delete(f"/trips/{trip['id']}")
    assert float(client.get("/plan/status", params={"year": 2026, "month": 9}).json()["trip_total"]) == 0.0


def test_variable_salary_uses_the_cautious_estimate_then_the_real_pay(client):
    client.put("/auth/ledger-settings", json={"cycle_start_day": 20})
    for m, amt in ((7, 12000), (8, 10000), (9, 11000)):
        _sms(client, f"【建设银行】您账户1234于{m}月20日09:19存入{amt}元,可用余额20000元。附言：工资。", 9, 19, day=19) if False else \
            client.post("/ingest", json={"source": "sms", "title": "x", "posted_at_ms": ms(2026, m, 20, 9, 19),
                "text": f"【建设银行】您账户1234于{m}月20日09:19存入{amt}元,可用余额20000元。附言：工资。"})
    p = client.get("/plan").json()
    assert float(p["estimated_income"]) == 10000.0          # the lowest of the last three, not the average
    client.put("/plan", json={"savings_target": 1000})
    before = client.get("/plan/status", params={"year": 2026, "month": 10}).json()   # payday not reached yet
    assert float(before["income_basis"]) == 10000.0
    st = client.get("/plan/status", params={"year": 2026, "month": 9}).json()
    assert float(st["income_basis"]) == 11000.0              # real pay arrived: use it


def test_dismissed_trip_suggestion_is_not_offered_again(client):
    for h in range(3):
        client.post("/ingest", json={"source": "sms", "title": "x", "posted_at_ms": ms(2026, 10, 3, 9 + h, 0),
            "text": f"【建设银行】您账户1234于10月3日{9 + h}:00向微信支付-ETC支出{20 + h}元,可用余额900元。"})
    s = client.get("/trips/suggestions").json()
    assert s and s[0]["start_date"] <= "2026-10-03"
    client.post("/trips/suggestions/dismiss", json={"start_date": s[0]["start_date"], "end_date": s[0]["end_date"]})
    assert client.get("/trips/suggestions").json() == []


def test_a_learned_shop_is_recognised_through_any_payment_channel(client):
    cats = {c["name"]: c["id"] for c in client.get("/categories").json()}
    first = _sms(client, "【建设银行】您账户1234于9月27日12:00向支付宝外部商户-某贸易有限公司支出9元,可用余额900元。", 12, 0, day=27)["transaction"]
    client.put(f"/transactions/{first['id']}", json={"category_id": cats["交通/酒店"]})
    later = _sms(client, "【建设银行】您账户1234于10月5日15:20向微信支付-某贸易有限公司支出6元,可用余额890元。", 15, 20, day=5)["transaction"]
    assert later["category_id"] == cats["交通/酒店"] and later["needs_review"] is False
    again = _sms(client, "【建设银行】您账户1234于10月6日15:20向支付宝-某贸易有限公司支出5元,可用余额880元。", 15, 20, day=6)["transaction"]
    assert again["category_id"] == cats["交通/酒店"]


def test_travel_agency_and_airline_purchases_are_travel_not_entertainment(client):
    cats = {c["id"]: c["name"] for c in client.get("/categories").json()}
    for shop in ("支付宝外部商户-携程旅行网", "支付宝-中国东方航空股份有限公司", "支付宝-中国南方航空", "支付宝-春秋航空"):
        r = _sms(client, f"【某银行】您账户1234于10月7日11:26向{shop}支出748.95元,可用余额900元。", 11, 26, day=7)
        assert cats[r["transaction"]["category_id"]] == "交通/酒店", shop


def test_hema_goes_to_food(client):
    cats = {c["id"]: c["name"] for c in client.get("/categories").json()}
    r = _sms(client, "【某银行】您账户1234于10月7日12:00向支付宝-盒马支出29.9元,可用余额900元。", 12, 0, day=7)
    assert cats[r["transaction"]["category_id"]] == "餐饮"


def test_a_trip_without_auto_tag_takes_only_what_the_user_adds(client):
    client.put("/auth/ledger-settings", json={"cycle_start_day": 20})
    flight = _sms(client, "【某银行】您账户1234于10月7日11:26向支付宝外部商户-携程旅行网支出748.95元,可用余额9000元。", 11, 26, day=7)["transaction"]
    _sms(client, "【某银行】您账户1234于10月7日12:30向美团外卖-某面馆支出30元,可用余额8000元。", 12, 30, day=7)
    trip = client.post("/trips", json={"name": "出差", "start_date": "2026-10-07", "end_date": "2026-10-09",
                                       "auto_tag": False}).json()
    assert trip["count"] == 0                                    # the meal inside the date range is NOT swallowed
    assert client.post(f"/trips/{trip['id']}/add/{flight['id']}").json()["count"] == 1
    on = client.post("/trips", json={"name": "自动", "start_date": "2026-10-07", "end_date": "2026-10-07", "kind": "personal"}).json()
    assert on["count"] >= 1                                      # default behaviour unchanged for ordinary trips


def test_bill_reminders_show_five_days_ahead_and_vanish_when_paid(client):
    from datetime import date
    from app.fixed import reminders
    items = [
        {"name": "Demo rent", "monthly": 4900, "remind": {"months": [3, 6, 9, 12], "before_days": 5, "amount": 14700}},
        {"name": "Demo node", "monthly": 138, "match_amount": [138], "remind": {"before_days": 5}},
        {"name": "Demo plain", "monthly": 10},
    ]
    never = lambda it: False
    assert reminders(items, date(2026, 11, 20), never) == []                               # too early
    got = {r["name"]: r for r in reminders(items, date(2026, 11, 26), never)}
    assert set(got) == {"Demo node"} and got["Demo node"]["days_left"] == 4                # rent is not due in November
    got = {r["name"]: r for r in reminders(items, date(2026, 12, 26), never)}
    assert set(got) == {"Demo rent", "Demo node"} and float(got["Demo rent"]["amount"]) == 14700
    assert [r["name"] for r in reminders(items, date(2026, 12, 28), lambda it: it["name"] == "Demo node")] == ["Demo rent"]
    assert client.get("/plan/reminders").status_code == 200


CSAIR = ("【南航】您的机票已于2026-10-07支付成功。乘机人张三，票号7840000000001， 10月08日 CZ1234航班经济舱，上海(上海虹桥国际机场) 航站楼T2 08:35-"
         "北京(北京大兴国际机场)  10:45。为保障您的出行，请于航班起飞前30分钟前完成乘机登记手续。")
AGENT_OUT = ("【某航旅】尊敬的客户：您已成功预定10月12日北京首都到上海虹桥T2，东航MU1000，21:00起飞-23:10到达，经济舱，乘机人张三(证件号码:110000000000000000)，"
             "票价：(票价1000 机建税100 燃油费100元)/人 8元服务费/人, 票号：7810000000002,建议您国内航班不少于90分钟到达机场。")
AGENT_SITE = ("【某航旅】尊敬的客户：您已成功预定10月09日上海虹桥T2到兰州T3，东航MU2000，07:40起飞-11:00到达，经济舱;10月09日兰州T3到嘉峪关，东航MU2001，14:30起飞-16:05到达，经济舱，"
              "乘机人张三(证件号码:110000000000000000)，票价：(票价900 机建税100 燃油费100元)/人 8元服务费/人, 票号：7810000000003,建议您。")


def _flight_sms(client, text, day=7, h=10):
    return client.post("/ingest", json={"source": "sms", "title": "x", "text": text, "posted_at_ms": ms(2026, 10, day, h, 0)}).json()


def _pay(client, merchant, amount, day=7):
    return _sms(client, f"【某银行】您账户1234于10月{day}日09:00向支付宝外部商户-{merchant}支出{amount}元,可用余额9000元。", 9, 0, day=day)



def test_flight_sms_parse():
    from app.flights import parse_flights
    f = parse_flights(CSAIR, datetime(2026, 10, 7, 10, 0))
    assert [(x["flight_no"], x["origin"], x["dest"], x["depart_at"].strftime("%m-%d %H:%M")) for x in f] == [("CZ1234", "上海", "北京", "10-08 08:35")]
    two = parse_flights(AGENT_SITE, datetime(2026, 10, 7, 10, 0))
    assert [(x["flight_no"], x["origin"], x["dest"]) for x in two] == [("MU2000", "上海", "兰州"), ("MU2001", "兰州", "嘉峪关")]
    assert float(two[0]["price"]) == 1108


def test_mileage_notes_are_not_failed_payments(client):
    r = _flight_sms(client, "【东方航空】尊敬的张三会员 :感谢您于2026-09-18 乘坐MU6676航班,舱位S ,累积里程积分736点,定级里程1614公里,定级次数1.0次,消费金额920元,详情请关注公众号。")
    assert r["status"] == "ignored"


def test_a_posting_booked_by_others_leaves_no_trace(client):
    client.put("/auth/ledger-settings", json={"owner_names": "张三"})
    _flight_sms(client, AGENT_SITE, day=3)
    _pay(client, "某超市", 25)                                                # ordinary spending is not evidence of anything
    assert client.get("/trips").json() == []
    assert client.get("/transactions").json()[0]["amount"] == "25.00" or float(client.get("/transactions").json()[0]["amount"]) == 25


def test_fixed_items_can_be_marked_paid_for_the_cycle_or_ahead(client):
    from app.fixed import marked_paid, reminders
    from datetime import date
    client.put("/auth/ledger-settings", json={"cycle_start_day": 20})
    client.put("/plan", json={"savings_target": "100", "fixed_items": [
        {"name": "Demo node", "monthly": 138, "tracked": True, "remind": {"before_days": 5}},
        {"name": "Demo parking", "monthly": 300, "tracked": True, "remind": {"before_days": 5}}]})
    st = client.get("/plan/status").json()
    assert {f["name"]: f["state"] for f in st["fixed_items"]} == {"Demo node": "waiting", "Demo parking": "waiting"}
    client.post("/plan/fixed-mark", json={"name": "Demo node", "paid": True})
    far = date.today().replace(year=date.today().year + 1).isoformat()
    client.post("/plan/fixed-mark", json={"name": "Demo parking", "paid_until": far})
    got = {f["name"]: f for f in client.get("/plan/status").json()["fixed_items"]}
    assert got["Demo node"]["state"] == "paid" and "手动" in got["Demo node"]["paid_note"]
    assert got["Demo parking"]["state"] == "paid" and got["Demo parking"]["paid_note"].startswith("已付到")
    client.post("/plan/fixed-mark", json={"name": "Demo node", "paid": False})
    assert {f["name"]: f["state"] for f in client.get("/plan/status").json()["fixed_items"]}["Demo node"] == "waiting"
    # paid in advance: the reminder is for the date it runs out, not for the month end
    it = {"name": "P", "monthly": 300, "remind": {"before_days": 5}, "paid_until": "2026-11-20"}
    never = lambda i: False
    assert reminders([it], date(2026, 10, 26), never) == []
    assert [r["name"] for r in reminders([it], date(2026, 11, 16), never)] == ["P"]
    assert reminders([dict(it, paid_cycles=["2026-10"])], date(2026, 11, 16), never, "2026-10") == []


def test_correcting_a_shop_fixes_all_its_old_transactions_and_categories_follow_the_users_order(client):
    cats = {c["name"]: c["id"] for c in client.get("/categories").json()}
    _sms(client, "【某银行】您账户1234于10月5日12:00向支付宝外部商户-某某炸鸡腿支出12元,可用余额900元。", 12, 0, day=5)
    _sms(client, "【某银行】您账户1234于10月6日12:00向京东支付-京东商城-某某炸鸡腿支出13元,可用余额890元。", 12, 0, day=6)
    first = client.get("/transactions").json()
    for t in first:
        client.put(f"/transactions/{t['id']}", json={"category_id": cats["购物"], "needs_review": False})   # old, confidently wrong
    one = first[0]
    client.put(f"/transactions/{one['id']}", json={"category_id": cats["餐饮"]})
    assert {t["category_id"] for t in client.get("/transactions").json()} == {cats["餐饮"]}
    # categories: biggest spenders first, until the user drags them
    order = [c["name"] for c in client.get("/categories", params={}).json() if c["tx_type"] == "expense"]
    assert order[0] == "餐饮"
    ids = [c["id"] for c in client.get("/categories").json() if c["tx_type"] == "expense"]
    client.put("/categories/order", json={"tx_type": "expense", "ids": list(reversed(ids))})
    assert [c["id"] for c in client.get("/categories").json() if c["tx_type"] == "expense"] == list(reversed(ids))


def test_a_balance_in_the_title_is_not_the_amount():
    p = parse_message("alipay", "你的亲情卡剩余9203.06元", "某某使用你赠送的亲情卡消费8.90元", datetime(2026, 10, 7, 18, 41))
    assert p is not None and str(p.amount) == "8.90" and p.tx_type == "expense"


def _tx(client):
    return client.get("/transactions", params={"limit": 50}).json()


def test_hotels_are_lodging_and_noodle_wraps_are_food(client):
    _sms(client, "【某银行】您账户1234于10月6日12:00向支付宝外部商户-某某酒店管理有限公司支出300元,可用余额900元。", 12, 0)
    _sms(client, "【某银行】您账户1234于10月6日13:00向微信支付-某某驴肉火烧支出20元,可用余额880元。", 13, 0)
    cats = {c["id"]: c["name"] for c in client.get("/categories").json()}
    got = {t["merchant"]: cats[t["category_id"]] for t in _tx(client)}
    assert got["支付宝外部商户-某某酒店管理有限公司"] == "交通/酒店" and got["微信支付-某某驴肉火烧"] == "餐饮"


def test_a_platform_is_never_learned_and_a_rule_matches_the_shop_not_the_text(client):
    cats = {c["name"]: c["id"] for c in client.get("/categories").json()}
    _sms(client, "【某银行】您账户1234于10月6日12:00向微信支付-美团支出137.5元,可用余额900元。", 12, 0)
    _sms(client, "【某银行】您账户1234于10月6日12:05向美团支付-美团骑行支出0.99元,可用余额899元。", 12, 5)
    rows = {t["merchant"]: t for t in _tx(client)}
    big, bike = rows["微信支付-美团"], rows["美团支付-美团骑行"]
    client.put(f"/transactions/{big['id']}", json={"category_id": cats["人情"]})         # correcting the dinner...
    rows = {t["merchant"]: t for t in _tx(client)}
    assert rows["微信支付-美团"]["category_id"] == cats["人情"]
    assert rows["美团支付-美团骑行"]["category_id"] == bike["category_id"]                  # ...leaves the bike alone
    assert client.get("/categories").status_code == 200
    # and no rule was created for a platform: the next Meituan payment is judged on its own
    _sms(client, "【某银行】您账户1234于10月7日12:00向微信支付-美团支出9元,可用余额800元。", 12, 0, day=7)
    nxt = [t for t in _tx(client) if t["amount"] == "9.00"][0]
    assert nxt["category_id"] != cats["人情"] or nxt["needs_review"] is True


def test_the_second_report_of_a_shop_gets_the_learned_category_even_when_the_first_had_no_name(client):
    cats = {c["name"]: c["id"] for c in client.get("/categories").json()}
    _sms(client, "【某银行】您账户1234于10月5日12:00向支付宝外部商户-某某专车支出20元,可用余额900元。", 12, 0, day=5)
    first = _tx(client)[0]
    client.put(f"/transactions/{first['id']}", json={"category_id": cats["交通/酒店"]})
    # a wallet notification arrives first (no shop name, so a guess), then the bank SMS brings the name
    client.post("/ingest", json={"source": "alipay", "title": "支付宝", "text": "你有一笔31.83元的支出，点此查看详情。", "posted_at_ms": ms(2026, 10, 6, 21, 17)})
    _sms(client, "【某银行】您账户1234于10月6日21:17向支付宝外部商户-某某专车支出31.83元,可用余额800元。", 21, 17)
    row = [t for t in _tx(client) if t["amount"] == "31.83"]
    assert len(row) == 1 and row[0]["category_id"] == cats["交通/酒店"] and row[0]["needs_review"] is False


def test_a_family_card_payment_announced_twice_is_one_record(client):
    t0 = ms(2026, 10, 6, 13, 2)
    client.post("/ingest", json={"source": "alipay", "title": "你的亲情卡剩余9203.06元", "text": "某某使用你赠送的亲情卡消费14.00元", "posted_at_ms": t0})
    client.post("/ingest", json={"source": "alipay", "title": "支付宝", "text": "你有一笔14.00元的支出，点此查看详情。", "posted_at_ms": t0 + 1000})
    _sms(client, "【某银行】您账户1234于10月6日13:02向支付宝外部商户-某某馄饨支出14元,可用余额900元。", 13, 2)
    rows = [t for t in _tx(client) if t["amount"] == "14.00"]
    assert len(rows) == 1 and rows[0]["merchant"] == "支付宝外部商户-某某馄饨"


def test_chat_messages_are_not_kept(client):
    from app.database import SessionLocal
    from app import models
    client.post("/ingest", json={"source": "wechat", "title": "某人", "text": "今晚吃什么", "posted_at_ms": ms(2026, 10, 6, 13, 2)})
    with SessionLocal() as db:
        ev = db.query(models.RawEvent).order_by(models.RawEvent.id.desc()).first()
        assert ev.status == "ignored" and ev.text == "" and ev.title == ""


def test_update_downloads_need_the_secret_link(client, tmp_path, monkeypatch):
    (tmp_path / "App-1.apk").write_bytes(b"apk")
    monkeypatch.setenv("LEDGER_UPDATE_DIR", str(tmp_path))
    monkeypatch.setenv("LEDGER_UPDATE_TOKEN", "s3cret")
    assert client.get("/update/s3cret/App-1.apk").content == b"apk"
    assert client.get("/update/wrong/App-1.apk").status_code == 404
    assert client.get("/update/s3cret/..%2Fetc.apk").status_code == 404
    monkeypatch.delenv("LEDGER_UPDATE_TOKEN")
    assert client.get("/update/s3cret/App-1.apk").status_code == 404


def test_my_car_category_and_its_report(client):
    cats = {c["name"]: c["id"] for c in client.get("/categories").json()}
    assert "我的车" in cats and "交通/酒店" in cats
    _sms(client, "【某银行】您账户1234于10月5日12:00向微信支付-中国石化某某加油站支出300元,可用余额900元。", 12, 0, day=5)
    _sms(client, "【某银行】您账户1234于10月6日12:00向微信支付-某某汽修保养支出500元,可用余额400元。", 12, 0, day=6)
    _sms(client, "【某银行】您账户1234于10月6日13:00向支付宝外部商户-高德打车支出30元,可用余额370元。", 13, 0, day=6)
    got = {t["merchant"]: t["category_id"] for t in client.get("/transactions", params={"limit": 50}).json()}
    assert got["微信支付-中国石化某某加油站"] == cats["我的车"] and got["微信支付-某某汽修保养"] == cats["我的车"]
    assert got["支付宝外部商户-高德打车"] == cats["交通/酒店"]
    rep = client.get("/analysis/car", params={"range": "year"}).json()
    by = {b["key"]: b for b in rep["buckets"]}
    assert float(by["fuel"]["total"]) == 300 and float(by["repair"]["total"]) == 500 and float(rep["core_total"]) == 800
    assert rep["fuel"]["count"] == 1 and float(rep["fuel"]["avg"]) == 300


def test_a_parking_fixed_item_counts_as_parking_in_the_car_report(client):
    client.put("/plan", json={"savings_target": "100", "fixed_items": [{"name": "停车费", "monthly": 300, "category": "我的车", "match_amount": [300], "match_merchants": ["某某物业"]}]})
    _sms(client, "【某银行】您账户1234于10月5日12:00向微信支付-某某物业服务有限公司支出300元,可用余额900元。", 12, 0, day=5)
    rep = client.get("/analysis/car", params={"range": "year"}).json()
    by = {b["key"]: b for b in rep["buckets"]}
    assert float(by["parking"]["total"]) == 300 and float(by["other"]["total"]) == 0


def test_an_unreadable_ticket_message_is_kept_so_a_rule_can_be_written_from_it(client):
    odd = "【某平台】您的订单已出票成功，国航CA1234航班，10月12日 北京-上海，请按时乘机。"
    r = _flight_sms(client, odd)
    assert r["status"] == "failed"
    assert client.get("/ingest/failed").json()[0]["text"].startswith("【某平台】您的订单已出票成功")
    ad = _flight_sms(client, "【某航空】升级公务舱优惠，航班CA1234机票立减200元", day=8)
    assert ad["status"] == "ignored"

def test_a_travel_site_ticket_message_is_not_a_payment_and_opens_no_trip(client):
    client.put("/auth/ledger-settings", json={"owner_names": "张三"})
    r = _flight_sms(client, "【携程】订单尾号38874087，首都-虹桥，机票出票成功，出行必读：https://sdp.example.com/x ，拒收请回复R", day=9)
    assert r["status"] == "flight"
    assert client.get("/trips").json() == [] and client.get("/transactions").json() == []



def test_importing_a_statement_adds_once_and_skips_what_sms_already_saw(client):
    from app.database import SessionLocal
    from app.importer import import_rows
    from app import models
    _sms(client, "【建设银行】您账户1234于10月6日21:25向淘宝支出2元,可用余额800.00元。", 21, 25)
    rows = [
        {"key": "1", "when": datetime(2026, 10, 6, 21, 25), "amount": "2", "tx_type": "expense", "merchant": "淘宝", "account": "建设银行1234"},
        {"key": "2", "when": datetime(2026, 9, 10, 16, 44), "amount": "300", "tx_type": "expense", "merchant": "某某汽修·机油", "note": "机油保养", "account": "某银行9545", "category": "我的车", "split": True},
        {"key": "3", "when": datetime(2026, 9, 10, 16, 44), "amount": "200", "tx_type": "expense", "merchant": "某某汽修·刹车片", "account": "某银行9545", "category": "我的车", "split": True},
        {"key": "4", "when": datetime(2026, 9, 25, 15, 2), "amount": "4000", "tx_type": "income", "merchant": "公积金提取", "account": "某银行9545", "category": "公积金"},
    ]
    with SessionLocal() as db:
        ledger = db.query(models.Ledger).first()
        user = db.query(models.User).first()
        first = import_rows(db, ledger.id, user.id, rows, "demo")
        second = import_rows(db, ledger.id, user.id, rows, "demo")
    assert first == {"added": 3, "duplicate": 0, "seen": 1, "transfers_paired": 0} and second["added"] == 0 and second["duplicate"] == 4
    cats = {c["id"]: c["name"] for c in client.get("/categories").json()}
    got = {t["merchant"]: cats.get(t["category_id"]) for t in client.get("/transactions", params={"limit": 50}).json()}
    assert got["某某汽修·机油"] == "我的车" and got["公积金提取"] == "公积金"
    rep = client.get("/analysis/car", params={"range": "12m"}).json()
    by = {b["key"]: float(b["total"]) for b in rep["buckets"]}
    assert by["repair"] == 500                                   # oil and brake pads are upkeep
    # a category the user chose is not re-filed by a fixed item that happens to match
    client.put("/plan", json={"fixed_items": [{"name": "Mum", "monthly": 4000, "category": "家人", "match_amount": [4000]}]})
    from app.maintenance import apply_fixed_items
    with SessionLocal() as db:
        apply_fixed_items(db)
    cats2 = {c["id"]: c["name"] for c in client.get("/categories").json()}
    assert {t["merchant"]: cats2.get(t["category_id"]) for t in client.get("/transactions", params={"limit": 50}).json()}["公积金提取"] == "公积金"


def test_imported_rows_are_filed_like_live_ones_and_own_transfers_pair_up(client):
    from app.database import SessionLocal
    from app.importer import import_rows
    from app import models
    _sms(client, "【建设银行】您账户8714于9月26日20:00存入5000元,可用余额6000.00元。", 20, 0, day=26)
    rows = [
        {"key": "a", "when": datetime(2026, 10, 1, 12, 0), "amount": "30", "tx_type": "expense", "merchant": "微信支付-某某火烧", "account": "某银行9545"},
        {"key": "b", "when": datetime(2026, 10, 6, 12, 0), "amount": "50", "tx_type": "expense", "merchant": "微信支付-某某未知小店", "account": "某银行9545"},
        {"key": "t", "when": datetime(2026, 10, 6, 20, 0), "amount": "5000", "tx_type": "expense", "merchant": "本人", "account": "某银行9545", "is_transfer": True},
    ]
    with SessionLocal() as db:
        ledger = db.query(models.Ledger).first(); user = db.query(models.User).first()
        got = import_rows(db, ledger.id, user.id, rows, "t2")
    assert got["added"] == 3
    cats = {c["id"]: c["name"] for c in client.get("/categories").json()}
    by = {t["merchant"]: t for t in client.get("/transactions", params={"limit": 50}).json()}
    assert cats[by["微信支付-某某火烧"]["category_id"]] == "餐饮" and by["微信支付-某某火烧"]["needs_review"] is False
    assert by["微信支付-某某未知小店"]["needs_review"] is True               # a guess is flagged, as for a live payment


def test_an_unnamed_wechat_deduction_is_learned_but_a_named_one_still_follows_its_shop(client):
    cats = {c["name"]: c["id"] for c in client.get("/categories").json()}
    client.post("/ingest", json={"source": "wechat", "title": "微信支付", "text": "已扣费¥7.90", "posted_at_ms": ms(2026, 10, 6, 8, 30)})
    first = [t for t in client.get("/transactions", params={"limit": 50}).json() if t["amount"] == "7.90"][0]
    assert first["needs_review"] is True
    client.put(f"/transactions/{first['id']}", json={"category_id": cats["购物"]})
    client.post("/ingest", json={"source": "wechat", "title": "微信支付", "text": "已扣费¥9.90", "posted_at_ms": ms(2026, 10, 7, 8, 30)})
    nxt = [t for t in client.get("/transactions", params={"limit": 50}).json() if t["amount"] == "9.90"][0]
    assert nxt["category_id"] == cats["购物"] and nxt["needs_review"] is False
    # when the bank SMS for the same deduction brings a shop name, the shop decides
    client.post("/ingest", json={"source": "wechat", "title": "微信支付", "text": "已扣费¥20.00", "posted_at_ms": ms(2026, 10, 8, 9, 0)})
    _sms(client, "【某银行】您账户1234于10月8日09:00向微信支付-某某驴肉火烧支出20元,可用余额900元。", 9, 0, day=8)
    row = [t for t in client.get("/transactions", params={"limit": 50}).json() if t["amount"] == "20.00"][0]
    assert row["category_id"] == cats["餐饮"]


def test_a_wallet_notice_no_bank_sms_joined_is_set_aside_and_counts_again_if_the_sms_comes_late(client):
    from datetime import timedelta
    from app.database import SessionLocal
    from app import models
    from app.maintenance import sweep_wallet_only, WALLET_ONLY_NOTE
    client.post("/ingest", json={"source": "wechat", "title": "微信支付", "text": "已扣费¥7.90", "posted_at_ms": ms(2026, 10, 6, 8, 30)})
    with SessionLocal() as db:
        assert sweep_wallet_only(db) == 0                      # too fresh: the SMS may still be on its way
        for x in db.query(models.Transaction).all():
            x.created_at = x.created_at - timedelta(hours=1)
        db.commit()
        assert sweep_wallet_only(db) == 1
    assert not [x for x in client.get("/transactions", params={"limit": 50}).json() if x["amount"] == "7.90"]       # left out of the plain list
    t = [x for x in client.get("/transactions", params={"limit": 50, "kind": "transfer"}).json() if x["amount"] == "7.90"][0]
    assert t["is_transfer"] is True and t["note"] == WALLET_ONLY_NOTE
    s = client.get("/transactions/summary/monthly", params={"year": 2026, "month": 10}).json()
    assert float(s["total_expense"]) == 0
    _sms(client, "【某银行】您账户1234于10月6日08:30向微信支付-某某小店支出7.9元,可用余额900元。", 8, 30, day=6)
    t = [x for x in client.get("/transactions", params={"limit": 50}).json() if x["amount"] == "7.90"]
    assert len(t) == 1 and t[0]["is_transfer"] is False and t[0]["merchant"] == "微信支付-某某小店"


def test_family_card_filter_and_hospital_payments_are_medical(client):
    from app.database import SessionLocal
    from app import models
    _sms(client, "【某银行】您账户1234于10月6日12:00向微信支付-上海市某某中心医院缴费支出40元,可用余额900元。", 12, 0, day=6)
    _sms(client, "【某银行】您账户1234于10月6日13:00向支付宝-淘宝-某某支出99元,可用余额800元。", 13, 0, day=6)
    cats = {c["id"]: c["name"] for c in client.get("/categories").json()}
    rows = {t["merchant"]: t for t in client.get("/transactions", params={"limit": 50}).json()}
    assert cats[rows["微信支付-上海市某某中心医院缴费"]["category_id"]] == "医疗"
    with SessionLocal() as db:
        t = db.get(models.Transaction, rows["支付宝-淘宝-某某"]["id"]); t.family_card = True; db.commit()
    assert [x["amount"] for x in client.get("/transactions", params={"kind": "family"}).json()] == ["99.00"]
    assert [x["amount"] for x in client.get("/transactions", params={"kind": "mine"}).json()] == ["40.00"]
    cyc = client.get("/analysis/cycle").json()
    assert float(cyc["family_total"]) == 99


def test_the_user_can_say_which_kind_of_car_cost_a_payment_is(client):
    _sms(client, "【某银行】您账户1234于10月5日12:00向微信支付-某某汽车服务中心支出300元,可用余额900元。", 12, 0, day=5)
    rep = client.get("/analysis/car", params={"range": "year"}).json()
    item = [i for b in rep["buckets"] for i in b["items"] if float(i["amount"]) == 300][0]
    assert {b["key"]: b for b in rep["buckets"]}["repair"]["desc"]
    client.put(f"/transactions/{item['id']}", json={"car_bucket": "parts"})
    rep = client.get("/analysis/car", params={"range": "year"}).json()
    by = {b["key"]: b for b in rep["buckets"]}
    assert float(by["parts"]["total"]) == 300 and by["parts"]["items"][0]["manual"] is True and float(by["repair"]["total"]) == 0
    assert {c["key"] for c in rep["choices"]} >= {"fuel", "repair", "insurance", "other"}


def test_a_fixed_item_matches_its_payee_and_a_nameless_payment_is_not_guessed_as_food(client):
    cats = {c["id"]: c["name"] for c in client.get("/categories").json()}
    client.put("/plan", json={"fixed_items": [{"name": "Mum", "monthly": 1000, "category": "家人", "match_amount": [1000],
                                               "match_core": ["微信", "微信转账"], "match_core_part": ["妈妈"]}]})
    _sms(client, "【某银行】您账户1234于10月20日09:00向微信转账支出1000元,可用余额900元。", 9, 0, day=20)
    _sms(client, "【某银行】您账户1234于10月21日09:00向微信支付-某某汽修支出1000元,可用余额800元。", 9, 0, day=21)
    _sms(client, "【某银行】您账户1234于10月22日09:00向微信支付支出18元,可用余额700元。", 9, 0, day=22)
    got = {t["amount"]: cats[t["category_id"]] for t in client.get("/transactions", params={"limit": 20}).json()}
    assert got["1000.00"] in ("家人", "我的车")
    rows = client.get("/transactions", params={"limit": 20}).json()
    by = {t["merchant"]: cats[t["category_id"]] for t in rows}
    assert by["微信"] == "家人" and by["微信支付-某某汽修"] == "我的车"


def test_signed_in_users_can_fetch_the_latest_build(client, tmp_path, monkeypatch):
    (tmp_path / "Ledger-v1.apk").write_bytes(b"apk")
    (tmp_path / "version.json").write_text('{"versionCode": 11, "versionName": "1.0", "apk": "Ledger-v1.apk", "notes": ["x"]}', encoding="utf-8")
    monkeypatch.setenv("LEDGER_UPDATE_DIR", str(tmp_path))
    got = client.get("/app-update/latest")
    assert got.status_code == 200 and got.json()["versionCode"] == 11
    assert client.get("/app-update/apk").content == b"apk"


def test_car_upkeep_counts_down_from_the_odometer(client):
    client.post("/carcare/odometer", json={"km": 100000, "on": "2026-01-01"})
    client.post("/carcare/odometer", json={"km": 103000, "on": "2026-04-11"})        # 100 days -> 30 km/day
    client.post("/carcare/services", json={"item": "oil", "on": "2026-04-11", "km": 103000, "cost": "480"})
    client.put("/carcare/items/belt", json={"due_km": 130000})
    rep = client.get("/carcare").json()
    assert rep["odometer"]["per_day"] == 30.0
    by = {i["key"]: i for i in rep["items"]}
    assert by["oil"]["due_km"] == 111000 and by["oil"]["last"]["cost"] == "480.00"
    assert by["belt"]["due_km"] == 130000 and by["belt"]["status"] in ("ok", "soon")
    assert by["spark"]["status"] == "unknown"
    client.post("/carcare/odometer", json={"km": 112000})
    assert {i["key"]: i for i in client.get("/carcare").json()["items"]}["oil"]["status"] == "overdue"
    sid = client.get("/carcare").json()["history"][0]["id"]
    assert client.delete(f"/carcare/services/{sid}").status_code == 200


def test_sub_categories_are_guessed_learned_and_snacks_leave_shopping(client):
    cats = {c["name"]: c for c in client.get("/categories").json()}
    assert "住宿" not in cats and "日用" not in cats and cats["餐饮"]["subs"] == ["饭店", "外卖", "食材", "零食", "水果/酸奶"]
    assert cats["交通/酒店"]["subs"] == ["交通", "酒店"]
    cid = {n: c["id"] for n, c in cats.items()}

    def pay(shop, h, note=None):
        r = _sms(client, f"【建设银行】您账户1234于10月6日{h}:00向{shop}支出30元,可用余额900元。", h, 0)
        return client.get("/transactions", params={"limit": 50}).json()[0] if r else None

    snack = pay("京东支付-京东商城-三只松鼠旗舰店", 10)
    assert cats["餐饮"]["id"] == snack["category_id"] and snack["sub"] == "零食"            # food bought on a shopping platform
    hotel = pay("微信支付-全季酒店", 11)
    assert hotel["category_id"] == cid["交通/酒店"] and hotel["sub"] == "酒店"
    rest = pay("微信支付-老乡鸡", 12)
    assert rest["category_id"] == cid["餐饮"] and rest["sub"] == "饭店"
    shirt = pay("支付宝-淘宝-某某服饰旗舰店", 13)
    assert shirt["category_id"] == cid["购物"] and shirt["sub"] == "服装"
    unknown = pay("支付宝-淘宝-某某贸易有限公司", 14)
    assert unknown["category_id"] == cid["购物"] and unknown["sub"] is None
    # the user decides what that shop is: remembered for its next payment
    assert client.put(f"/transactions/{unknown['id']}", json={"sub": "日用"}).json()["sub"] == "日用"
    again = pay("支付宝-淘宝-某某贸易有限公司", 15)
    assert again["sub"] == "日用"
    assert client.put(f"/transactions/{again['id']}", json={"sub": "饭店"}).status_code == 400          # not a shopping sub
    got = client.get("/transactions/subs", params={"category_id": cid["购物"]}).json()
    assert {g["sub"] for g in got} >= {"服装", "日用"}


def test_jd_statement_fills_in_what_was_bought(client):
    import base64, io, zipfile
    _sms(client, "【建设银行】您账户1234于10月6日10:00向京东支付-京东商城-某某旗舰店支出59.90元,可用余额900元。", 10, 0)
    _sms(client, "【建设银行】您账户1234于10月7日12:00向京东支付-京东商城-某某店支出88元,可用余额800元。", 12, 0, day=7)
    csv_text = ("导出信息：\n共：3笔记录\n\n交易时间,商户名称,交易说明,金额,收/付款方式,交易状态,收/支,交易分类,交易订单号,商家订单号,备注\n"
                "2026-10-06 10:00:05\t,京东平台商户,某某牌洗衣液 家庭装,59.90,建设银行储蓄卡(1234),交易成功,支出,清洁纸品,111\t,222\t, ,\n"
                "2026-10-07 12:00:00\t,京东平台商户,某某汽车玻璃水 2L,88.00,建设银行储蓄卡(1234),交易成功,支出,汽车用品,333\t,444\t, ,\n"
                "2026-10-08 12:00:00\t,京东平台商户,没有对上的东西,9.00,建设银行储蓄卡(1234),交易成功,支出,其他网购,555\t,666\t, ,\n")
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("jd.csv", csv_text.encode("utf-8"))
    b64 = base64.b64encode(buf.getvalue()).decode()
    got = client.post("/import/jd", json={"zip_b64": b64, "password": "", "dry_run": False}).json()
    assert got["matched"] == 2 and got["unmatched"] == 1 and got["unmatched_list"][0]["title"].startswith("没有对上")
    cats = {c["id"]: c["name"] for c in client.get("/categories").json()}
    rows = {t["amount"]: t for t in client.get("/transactions").json()}
    assert rows["59.90"]["note"].startswith("某某牌洗衣液") and cats[rows["59.90"]["category_id"]] == "购物" and rows["59.90"]["sub"] == "日用"
    assert cats[rows["88.00"]["category_id"]] == "我的车"


def test_shop_app_notices_are_collected_only_when_they_are_order_news(client):
    def send(pkg, title, text):
        return client.post("/ingest", json={"source": pkg, "title": title, "text": text, "posted_at_ms": ms(2026, 10, 6, 10, 0)}).json()["status"]
    assert send("com.jingdong.app.mall", "京东", "您的订单【某某洗衣液】已发货, 预计明天送达") == "hint"
    assert send("com.jingdong.app.mall", "京东", "限时秒杀 满99减50 订单立减") == "ignored"
    assert send("com.xunmeng.pinduoduo", "拼多多", "您的包裹已签收") == "hint"
    assert send("com.xunmeng.pinduoduo", "拼多多", "您的包裹已签收") == "duplicate"
    assert client.get("/transactions").json() == []                     # collecting only: no money is created


def test_dog_things_get_their_own_category_and_delivery_platforms_are_always_delivery(client):
    cats = {c["name"]: c for c in client.get("/categories").json()}
    assert cats["狗狗"]["subs"] == ["狗粮", "狗砂", "零食", "玩具", "医疗", "其他"]

    def pay(shop, h):
        _sms(client, f"【建设银行】您账户1234于10月6日{h}:00向{shop}支出30元,可用余额900元。", h, 0)
        return client.get("/transactions", params={"limit": 50}).json()[0]
    dog = pay("京东支付-京东商城-冠能狗粮官方旗舰店", 10)
    assert dog["category_id"] == cats["狗狗"]["id"] and dog["sub"] == "狗粮"
    pad = pay("微信支付-某某宠物用品店", 11)
    assert pad["category_id"] == cats["狗狗"]["id"]
    eleme = pay("支付宝-饿了么/上海拉扎斯信息科技有限公司", 12)
    assert eleme["category_id"] == cats["餐饮"]["id"] and eleme["sub"] == "外卖"
    ramen = pay("支付宝-饿了么/拉扎斯网络科技(上海)有限公司 超市便利", 13)
    assert ramen["sub"] == "外卖"


def test_scan_code_payments_are_not_a_shop_zero_payments_are_ignored_and_a_payeeless_refund_finds_its_payment(client):
    cats = {c["name"]: c["id"] for c in client.get("/categories").json()}
    rid = client.put("/transactions/1", json={"category_id": cats["餐饮"]}) if False else None
    _sms(client, "【建设银行】您账户1234于10月6日10:00向微信支付-中心医院缴费支出3元,可用余额900元。", 10, 0)
    _sms(client, "【建设银行】您账户1234于10月6日10:01向微信支付-某便利店支出3元,可用余额897元。", 10, 1)
    r = _sms(client, "【建设银行】财付通于10月6日10:09向您账户1234消费退货存入3元,可用余额900元。", 10, 9)
    got = client.get("/transactions", params={"limit": 20}).json()
    refund = [t for t in got if t["tx_type"] == "income"][0]
    assert refund["refund_of_id"] is not None and refund["needs_review"] is False          # paired with the closest same-amount payment
    z = client.post("/ingest", json={"source": "com.eg.android.AlipayGphone", "title": "支付宝", "text": "支付宝: 已支付¥0.00", "posted_at_ms": ms(2026, 10, 6, 11, 0)}).json()
    assert z["status"] == "ignored"


def test_alipay_auto_deduct_bill_detail_page_is_also_read(client):
    # 免密支付/自动续费 shows no live "支付成功" screen at all - the only place it ever appears is the bill-detail
    # page in Alipay's own 账单 list. Two different real-world node texts for the same amount have been seen:
    # a bare negative number ("-10.90") and a worded one with a single decimal digit ("支出10.9元") - the exact
    # text pulled from a real device via adb logcat for the second case.
    page = "账单详情\n全部账单\n艾享**店\n-10.90\n自动扣款成功\n管理免密支付\n淘宝小额免密支付\n付款方式\n建设银行储蓄卡(8714)"
    got = client.post("/ingest", json={"source": "screen:alipay", "title": "", "text": page, "posted_at_ms": ms(2026, 10, 6, 1, 3)}).json()
    assert got["status"] == "hint" and float(got["amount"]) == 10.90 and got["payee"] == "艾享**店"

    page2 = ("艾享**店\n支出10.9元\n自动扣款成功\n管理免密支付\n淘宝小额免密支付\n支付时间\n2026-10-23 01:15:15\n"
             "2026-10-23 01:15:15\n付款方式\n建设银行储蓄卡(8714)\n支付奖励\n立即领取2积分")
    got2 = client.post("/ingest", json={"source": "screen:alipay", "title": "", "text": page2, "posted_at_ms": ms(2026, 10, 23, 1, 15)}).json()
    assert got2["status"] == "hint" and float(got2["amount"]) == 10.9 and got2["payee"] == "艾享**店"


def test_taobao_app_payment_page_is_also_read(client):
    # Taobao/Tmall's own checkout flow can finish the payment entirely inside their app (never opening Alipay),
    # so their package is read the same way, named "淘宝" rather than "支付宝"
    _sms(client, "【建设银行】您账户1234于10月6日18:31向支付宝-扫二维码付款充值支出88元,可用余额900元。", 18, 31)
    got = client.post("/ingest", json={"source": "screen:taobao", "title": "", "text": "某某数码旗舰店\n¥88.00\n支付成功\n查看订单", "posted_at_ms": ms(2026, 10, 6, 18, 32)}).json()
    assert got["status"] == "applied" and got["transaction"]["merchant"] == "淘宝-某某数码旗舰店"


def test_shop_name_read_from_the_wechat_payment_page_is_put_on_the_scan_code_payment(client):
    cats = {c["name"]: c["id"] for c in client.get("/categories").json()}
    names = {c["id"]: c["name"] for c in client.get("/categories").json()}
    # the page is read first, the payment arrives afterwards
    page = "上海某某汽修服务中心\n￥800.00\n支付成功\n完成"
    got = client.post("/ingest", json={"source": "screen:wechat", "title": "", "text": page, "posted_at_ms": ms(2026, 10, 6, 18, 31)}).json()
    assert got["status"] == "hint"
    _sms(client, "【建设银行】您账户1234于10月6日18:31向微信支付-扫二维码付款充值支出800元,可用余额900元。", 18, 31)
    t = client.get("/transactions").json()[0]
    assert t["merchant"] == "微信支付-上海某某汽修服务中心" and names[t["category_id"]] == "我的车"
    # the other order: payment first, page afterwards
    _sms(client, "【建设银行】您账户1234于10月7日12:00向微信支付-扫二维码付款充值支出36元,可用余额800元。", 12, 0, day=7)
    got = client.post("/ingest", json={"source": "screen:wechat", "title": "", "text": "某某面馆\n￥36.00\n支付成功\n完成", "posted_at_ms": ms(2026, 10, 7, 12, 1)}).json()
    assert got["status"] == "applied"
    t = [x for x in client.get("/transactions").json() if x["amount"] == "36.00"][0]
    assert t["merchant"] == "微信支付-某某面馆" and names[t["category_id"]] == "餐饮"
    assert client.post("/ingest", json={"source": "screen:wechat", "title": "", "text": "某某面馆\n￥36.00\n支付成功\n完成", "posted_at_ms": ms(2026, 10, 7, 12, 1)}).json()["status"] == "duplicate"


def test_payment_page_popup_category_choice_is_applied_when_the_sms_lands(client):
    cats = {c["name"]: c["id"] for c in client.get("/categories").json()}
    # the popup appears right when the screen says "支付成功", before the bank SMS exists yet
    page = "某某超市\n￥19.50\n支付成功\n完成"
    got = client.post("/ingest", json={"source": "screen:wechat", "title": "", "text": page, "posted_at_ms": ms(2026, 10, 6, 18, 31)}).json()
    assert got["status"] == "hint" and got["transaction"] is None and got["event_id"] is not None
    assert float(got["amount"]) == 19.50 and got["payee"] == "某某超市"   # the popup shows these immediately, before anything is matched
    r = client.put("/ingest/pending-category", json={"event_id": got["event_id"], "category_id": cats["狗狗"], "sub": "狗粮"})
    assert r.status_code == 200
    _sms(client, "【建设银行】您账户1234于10月6日18:31向微信支付-扫二维码付款充值支出19.5元,可用余额900元。", 18, 31)
    t = client.get("/transactions").json()[0]
    assert t["merchant"] == "微信支付-某某超市" and t["category_id"] == cats["狗狗"] and t["sub"] == "狗粮"
    assert t["needs_review"] is False
    # a stale / unmatched event id can't be used to inject a category into someone else's event
    assert client.put("/ingest/pending-category", json={"event_id": 999999, "category_id": cats["狗狗"]}).status_code == 404


def test_a_note_typed_on_the_popup_lands_on_the_record(client):
    cats = {c["name"]: c["id"] for c in client.get("/categories").json()}
    # picked on the payment page before the bank SMS exists: the note waits with the category
    got = client.post("/ingest", json={"source": "screen:wechat", "title": "", "text": "某某超市\n￥19.50\n支付成功\n完成",
                                       "posted_at_ms": ms(2026, 10, 6, 18, 31)}).json()
    assert client.put("/ingest/pending-category", json={"event_id": got["event_id"], "category_id": cats["餐饮"],
                                                        "sub": "零食", "note": "  给妈妈买的  "}).status_code == 200
    _sms(client, "【建设银行】您账户1234于10月6日18:31向微信支付-扫二维码付款充值支出19.5元,可用余额900元。", 18, 31)
    t = client.get("/transactions").json()[0]
    assert t["note"] == "给妈妈买的" and t["category_id"] == cats["餐饮"] and t["sub"] == "零食"
    # no note typed: the record keeps whatever note it had
    got2 = client.post("/ingest", json={"source": "screen:wechat", "title": "", "text": "另一家店\n￥8.00\n支付成功\n完成",
                                        "posted_at_ms": ms(2026, 10, 6, 19, 31)}).json()
    assert client.put("/ingest/pending-category", json={"event_id": got2["event_id"], "category_id": cats["餐饮"]}).status_code == 200
    _sms(client, "【建设银行】您账户1234于10月6日19:31向微信支付-扫二维码付款充值支出8元,可用余额890元。", 19, 31)
    t2 = client.get("/transactions").json()[0]
    assert t2["note"] != "给妈妈买的" and t2["category_id"] == cats["餐饮"]
    # a plain update that carries the picked category and the note together (the popup's normal path)
    r = client.put(f"/transactions/{t2['id']}", json={"category_id": cats["购物"], "sub": "日用", "needs_review": False, "note": "纸巾"}).json()
    assert r["note"] == "纸巾" and r["category_id"] == cats["购物"] and r["sub"] == "日用"


def test_payment_page_popup_gets_the_transaction_back_when_the_sms_already_landed(client):
    _sms(client, "【建设银行】您账户1234于10月6日18:31向微信支付-扫二维码付款充值支出50元,可用余额900元。", 18, 31)
    got = client.post("/ingest", json={"source": "screen:wechat", "title": "",
                                        "text": "某某书店\n￥50.00\n支付成功\n完成", "posted_at_ms": ms(2026, 10, 6, 18, 32)}).json()
    assert got["status"] == "applied" and got["transaction"] is not None
    cats = {c["name"]: c["id"] for c in client.get("/categories").json()}
    r = client.put(f"/transactions/{got['transaction']['id']}", json={"category_id": cats["教育"], "needs_review": False})
    assert r.status_code == 200 and r.json()["category_id"] == cats["教育"]


def test_changing_category_and_sub_in_one_request_for_a_new_shop(client):
    cats = {c["name"]: c["id"] for c in client.get("/categories").json()}
    _sms(client, "【建设银行】您账户1234于10月6日10:00向微信支付-某某宠物用品店支出88元,可用余额900元。", 10, 0)
    t = client.get("/transactions").json()[0]
    got = client.put(f"/transactions/{t['id']}", json={"category_id": cats["狗狗"], "sub": "狗粮", "needs_review": False})
    assert got.status_code == 200 and got.json()["sub"] == "狗粮"
    _sms(client, "【建设银行】您账户1234于10月7日10:00向微信支付-某某宠物用品店支出60元,可用余额800元。", 10, 0, day=7)
    nxt = client.get("/transactions").json()[0]
    assert nxt["sub"] == "狗粮"                                              # the shop's sub was learned


def test_a_person_named_payee_never_becomes_a_rule(client):
    cats = {c["name"]: c["id"] for c in client.get("/categories").json()}
    _sms(client, "【建设银行】您账户1234于10月6日10:00向支付宝-淘宝-饶佳美支出257元,可用余额900元。", 10, 0)
    t = client.get("/transactions").json()[0]
    assert client.put(f"/transactions/{t['id']}", json={"category_id": cats["狗狗"], "sub": "狗粮"}).status_code == 200
    _sms(client, "【建设银行】您账户1234于10月7日10:00向支付宝-淘宝-饶佳美支出30元,可用余额800元。", 10, 0, day=7)
    nxt = client.get("/transactions").json()[0]
    assert nxt["category_id"] != cats["狗狗"]                                # a seller's name says nothing about what the next purchase is
    assert not client.get("/transactions", params={"q": "饶佳美"}).json()[0]["sub"] == "狗粮"


def test_money_sent_to_the_spouse_is_a_transfer_not_spending(client):
    assert client.put("/auth/ledger-settings", json={"family_names": "马测试, 小兔"}).status_code == 200
    _sms(client, "【建设银行】您账户1234于10月6日10:00向小兔转账支出500元,可用余额900元。", 10, 0)
    t = client.get("/transactions").json()[0]
    assert t["is_transfer"] is True


def test_restaurant_with_mama_in_the_name_is_food_and_a_shopless_twin_notice_is_not_a_second_payment(client):
    names = {c["id"]: c["name"] for c in client.get("/categories").json()}
    _sms(client, "【建设银行】您账户1234于10月6日19:00向微信支付-忆家味妈妈菜·家宴·川菜(犀浦店)支出34元,可用余额900元。", 19, 0)
    t = client.get("/transactions").json()[0]
    assert names[t["category_id"]] == "餐饮"
    _sms(client, "【建设银行】您账户1234于10月6日20:00向支付宝-饿了么/上海拉扎斯信息科技有限公司支出8.8元,可用余额800元。", 20, 0)
    first = client.get("/transactions").json()[0]
    assert first["amount"] == "8.80"
    ali = lambda text, m: client.post("/ingest", json={"source": "com.eg.android.AlipayGphone", "title": "支付宝", "text": text, "posted_at_ms": ms(2026, 10, 6, 20, m)}).json()
    ali("你有一笔8.80元的支出", 1)
    rows = [x for x in client.get("/transactions", params={"limit": 20}).json() if x["amount"] == "8.80"]
    assert len(rows) == 1


def test_family_card_payment_announced_twice_by_alipay_stays_one_record_even_after_the_bank_sms_joined(client):
    def ali(title, text, m):
        return client.post("/ingest", json={"source": "com.eg.android.AlipayGphone", "title": title, "text": text, "posted_at_ms": ms(2026, 10, 6, 17, m)}).json()
    _sms(client, "【建设银行】您账户1234于10月6日17:10向支付宝-饿了么/上海拉扎斯信息科技有限公司支出8.8元,可用余额900元。", 17, 10)
    ali("你的亲情卡剩余871.00元", "M***Y（**怡）使用你赠送的亲情卡消费8.80元", 11)
    ali("交易提醒", "你有一笔8.80元的支出，点此查看详情。", 11)
    rows = [x for x in client.get("/transactions", params={"limit": 20}).json() if x["amount"] == "8.80"]
    assert len(rows) == 1


def test_family_card_spending_is_flagged_from_alipays_own_wording(client):
    _sms(client, "【建设银行】您账户1234于10月6日21:29向支付宝外部商户-某某网络科技有限公司支出14.9元,可用余额900元。", 21, 29)
    ali = lambda title, text, m: client.post("/ingest", json={"source": "com.eg.android.AlipayGphone", "title": title, "text": text, "posted_at_ms": ms(2026, 10, 6, 21, m)}).json()
    ali("你的亲情卡剩余8645.32元", "M***Y（**怡）使用你赠送的亲情卡消费14.90元", 29)
    t = [x for x in client.get("/transactions").json() if x["amount"] == "14.90"][0]
    assert t["family_card"] is True


def test_fruit_is_its_own_sub_of_food_not_groceries(client):
    cats = {c["name"]: c["id"] for c in client.get("/categories").json()}
    _sms(client, "【建设银行】您账户1234于10月6日10:00向支付宝-百果园支出38元,可用余额900元。", 10, 0)
    fruit = client.get("/transactions", params={"limit": 1}).json()[0]
    assert fruit["category_id"] == cats["餐饮"] and fruit["sub"] == "水果/酸奶"
    _sms(client, "【建设银行】您账户1234于10月6日11:00向支付宝-永辉超市支出60元,可用余额800元。", 11, 0)
    grocery = client.get("/transactions", params={"limit": 1}).json()[0]
    assert grocery["sub"] == "食材"


def test_yogurt_joins_fruit_as_one_sub_not_snacks(client):
    cats = {c["name"]: c["id"] for c in client.get("/categories").json()}
    _sms(client, "【建设银行】您账户1234于10月6日10:00向微信支付-光明酸奶专柜支出12元,可用余额900元。", 10, 0)
    yogurt = client.get("/transactions", params={"limit": 1}).json()[0]
    assert yogurt["category_id"] == cats["餐饮"] and yogurt["sub"] == "水果/酸奶"


def test_a_nameless_refund_matches_the_one_family_card_purchase_among_tied_amounts(client):
    cats = {c["name"]: c["id"] for c in client.get("/categories").json()}
    old = _sms(client, "【建设银行】您账户1234于7月15日10:00向京东支付-京东商城-某某自营旗舰店支出10.9元,可用余额900元。", 10, 0, day=15)
    fam = _sms(client, "【建设银行】您账户1234于10月3日22:34向支付宝-拼多多平台商户支出10.9元,可用余额800元。", 22, 34, day=3)
    client.put(f"/transactions/{fam['transaction']['id']}", json={}) if False else None
    # mark the pdd purchase as a family-card buy, the way the Alipay bill importer does
    import sys
    sys.path.insert(0, ".")
    from app.database import SessionLocal
    from app import models
    with SessionLocal() as db:
        t = db.query(models.Transaction).filter(models.Transaction.id == fam["transaction"]["id"]).first()
        t.family_card = True
        db.commit()
    r = _sms(client, "【建设银行】支付宝于10月18日19:09向您账户1234消费退货存入10.9元,可用余额810.9元。", 19, 9, day=18)
    assert r["transaction"]["refund_of_id"] == fam["transaction"]["id"]


def test_a_yearly_domain_bill_stays_out_of_the_plan_and_only_reminds_near_its_date():
    from datetime import date
    from app.fixed import reminders
    item = {"name": "域名 cuikexin.com", "monthly": 76, "hidden": True, "yearly": True, "paid_until": "2027-11-01",
            "remind": {"before_days": 30, "amount": 76}, "match_text": ["阿里云"]}
    never = lambda it: False
    assert reminders([item], date(2026, 11, 2), never) == []                 # just bought: nothing for a year
    assert reminders([item], date(2027, 9, 1), never) == []                  # still more than 30 days away
    got = reminders([item], date(2027, 10, 10), never)
    assert [r["name"] for r in got] == ["域名 cuikexin.com"] and got[0]["days_left"] == 22 and float(got[0]["amount"]) == 76.0
    assert reminders([item], date(2027, 11, 15), never)                      # a late renewal still shows for a month
    assert reminders([item], date(2027, 12, 5), never) == []


def test_a_hidden_item_never_shows_as_a_plan_row_and_its_renewal_rolls_the_date_forward(client):
    import json
    from datetime import timedelta
    from app.clock import now_local
    from app.database import SessionLocal
    from app import models
    today = now_local()
    due = (today.date() + timedelta(days=10))
    db = SessionLocal()
    led = db.query(models.Ledger).first()
    led.fixed_items = json.dumps([{"name": "域名", "monthly": 76, "hidden": True, "yearly": True, "paid_until": due.isoformat(),
                                   "remind": {"before_days": 30, "amount": 76}, "match_text": ["阿里云"], "category": "订阅服务"}])
    db.commit(); db.close()
    st = client.get("/plan/status").json()
    assert "域名" not in {i["name"] for i in st["fixed_items"]}
    got = client.get("/plan/reminders").json()
    assert [r["name"] for r in got] == ["域名"]                               # within its 30 days
    t = today
    client.post("/ingest", json={"source": "com.android.mms", "title": "建设银行", "posted_at_ms": int(t.replace(tzinfo=CN).timestamp() * 1000),
                                 "text": f"【建设银行】您账户1234于{t.month}月{t.day}日{t.hour:02d}:{t.minute:02d}向支付宝外部商户-阿里云计算有限公司支出76元,可用余额9000元。"})
    assert client.get("/plan/reminders").json() == []                         # renewed: the next date is a year on
    db = SessionLocal()
    new = json.loads(db.query(models.Ledger).first().fixed_items)[0]["paid_until"]
    db.close()
    assert new > (today.date() + timedelta(days=300)).isoformat()


def test_subcategories_can_be_added_and_deleted_and_a_sub_can_be_linked_to_a_fixed_item(client):
    from app.clock import now_local
    cats = {c["name"]: c for c in client.get("/categories").json()}
    sub = cats["订阅服务"]
    r = client.post(f"/categories/{sub['id']}/subs", json={"name": "视频会员"})
    assert r.status_code == 200 and "视频会员" in r.json()["subs"]
    assert client.post(f"/categories/{sub['id']}/subs", json={"name": "视频会员"}).status_code == 400
    tx = client.post("/transactions", json={"tx_type": "expense", "amount": "25", "category_id": sub["id"], "merchant": "某视频", "occurred_at": now_local().strftime("%Y-%m-%dT%H:%M:%S")}).json()
    assert client.put(f"/transactions/{tx['id']}", json={"sub": "视频会员"}).json()["sub"] == "视频会员"
    # link it to a new fixed item by hand
    s = client.post("/plan/fixed", json={"name": "视频", "monthly": "25", "match_sub": ["视频会员"]})
    assert s.status_code == 200
    row = next(f for f in s.json()["fixed_items"] if f["name"] == "视频")
    assert row["match_sub"] == ["视频会员"] and row["paid"] == "25.00" and row["editable"] is True
    s = client.post("/plan/fixed", json={"name": "视频会员", "old_name": "视频", "monthly": "30", "match_sub": ["视频会员"]}).json()
    assert [f["name"] for f in s["fixed_items"]].count("视频会员") == 1 and not any(f["name"] == "视频" for f in s["fixed_items"])
    s = client.delete("/plan/fixed", params={"name": "视频会员"}).json()
    assert not any(f["name"] == "视频会员" for f in s["fixed_items"])
    # deleting the sub only retires it from the choices: the payments already filed under it keep it
    r = client.delete(f"/categories/{sub['id']}/subs", params={"name": "视频会员"})
    assert "视频会员" not in r.json()["subs"]
    assert next(t for t in client.get("/transactions").json() if t["id"] == tx["id"])["sub"] == "视频会员"
    # ...even after the startup pass that tidies subs, and it can be brought back by adding the name again
    from app import subcats
    from app.database import SessionLocal
    from app.maintenance import adopt_deleted_subs
    db = SessionLocal(); adopt_deleted_subs(db); subcats.classify_all(db); db.close()
    assert next(t for t in client.get("/transactions").json() if t["id"] == tx["id"])["sub"] == "视频会员"
    assert client.get(f"/categories/{sub['id']}/subs/deleted").json() == ["视频会员"]
    r = client.post(f"/categories/{sub['id']}/subs", json={"name": "视频会员"})
    assert "视频会员" in r.json()["subs"] and client.get(f"/categories/{sub['id']}/subs/deleted").json() == []
    # deleted again and then forgotten for good: gone from the history list, and from the payments
    client.delete(f"/categories/{sub['id']}/subs", params={"name": "视频会员"})
    assert client.delete(f"/categories/{sub['id']}/subs/deleted", params={"name": "视频会员"}).json() == []
    assert next(t for t in client.get("/transactions").json() if t["id"] == tx["id"])["sub"] is None


def test_a_sub_category_linked_from_the_bookkeeping_side_turns_the_fixed_item_paid(client):
    from app.clock import now_local
    cats = {c["name"]: c for c in client.get("/categories").json()}
    sub = cats["订阅服务"]
    client.post(f"/categories/{sub['id']}/subs", json={"name": "视频会员"})
    client.post("/plan/fixed", json={"name": "视频", "monthly": "25"})
    tx = client.post("/transactions", json={"tx_type": "expense", "amount": "25", "category_id": sub["id"], "merchant": "某视频", "occurred_at": now_local().strftime("%Y-%m-%dT%H:%M:%S")}).json()
    client.put(f"/transactions/{tx['id']}", json={"sub": "视频会员"})
    row = lambda s: next(f for f in s["fixed_items"] if f["name"] == "视频")
    assert row(client.get("/plan/status").json())["state"] != "paid"
    s = client.post("/plan/fixed-link", json={"sub": "视频会员", "name": "视频"}).json()
    assert row(s)["state"] == "paid" and row(s)["match_sub"] == ["视频会员"]
    s = client.post("/plan/fixed-link", json={"sub": "视频会员"}).json()
    assert row(s)["state"] != "paid" and row(s)["match_sub"] == []


def test_a_bill_paid_for_two_cycles_stays_green_into_the_next_one(client):
    from datetime import timedelta
    from app.clock import now_local
    from app.database import SessionLocal
    from app import models
    import json
    db = SessionLocal()
    led = db.query(models.Ledger).first()
    led.cycle_start_day = 20
    led.fixed_items = json.dumps([{"name": "停车费", "monthly": 300, "tracked": True, "pot_cap": 900, "category": "我的车", "match_amount": [600, 300]}], ensure_ascii=False)
    db.commit(); db.close()
    cats = {c["name"]: c for c in client.get("/categories").json()}
    paid_on = now_local() - timedelta(days=40)
    client.post("/transactions", json={"tx_type": "expense", "amount": "600", "category_id": cats["我的车"]["id"], "occurred_at": paid_on.strftime("%Y-%m-%dT%H:%M:%S")})
    r = client.get("/plan/status")
    assert r.status_code == 200, r.text
    # paid 40 days ago: that cycle and the next are covered, so today (one or two cycles later) is still green or just ended
    db = SessionLocal()
    until = json.loads(db.query(models.Ledger).first().fixed_items)[0].get("paid_until")
    db.close()
    assert until and until > paid_on.date().isoformat()


def test_the_combined_us_node_sub_splits_into_two_each_linked_to_its_item(client):
    import json
    from app.database import SessionLocal
    from app.maintenance import split_us_nodes
    from app import models
    db = SessionLocal()
    led = db.query(models.Ledger).first()
    led.fixed_items = json.dumps([{"name": "美国节点·Kila", "monthly": 66, "match_text": ["朱勇"]}, {"name": "美国节点·干杯", "monthly": 138, "match_sub": ["美国节点"]}], ensure_ascii=False)
    db.commit()
    split_us_nodes(db)
    split_us_nodes(db)                                   # idempotent
    items = {i["name"]: i for i in json.loads(db.query(models.Ledger).first().fixed_items)}
    assert items["美国节点·Kila"]["match_sub"] == ["美国Kila"] and items["美国节点·干杯"]["match_sub"] == ["美国干杯"]
    db.close()
    cats = {c["name"]: c for c in client.get("/categories").json()}
    assert cats["订阅服务"]["subs"] == ["美国Kila", "美国干杯", "香港节点", "Claude", "域名"]


def test_a_login_token_never_expires(client):
    from jose import jwt
    from app.config import settings
    tok = client.post("/auth/login", data={"username": "u", "password": "p"}).json()["access_token"]
    assert "exp" not in jwt.get_unverified_claims(tok)
    assert client.get("/plan", headers={"Authorization": f"Bearer {tok}"}).status_code == 200


def test_retiring_business_trips_turns_them_into_plain_trips(client):
    from app.database import SessionLocal
    from app.maintenance import retire_business_trips
    t = client.post("/trips", json={"name": "出差", "start_date": "2026-10-07", "end_date": "2026-10-09"}).json()
    db = SessionLocal()
    try:
        db.query(models.Trip).filter(models.Trip.id == t["id"]).update({"kind": "business"})
        db.commit()
        retire_business_trips(db)
        assert db.get(models.Trip, t["id"]).kind == "personal"
    finally:
        db.close()


def test_a_bank_transfer_out_to_the_spouse_by_name_is_a_transfer_not_spending(client):
    client.put("/auth/ledger-settings", json={"family_names": "马方怡,兔兔"})
    r = _sms(client, "【建设银行】您账户8714于10月7日15:32向马方怡电子汇出支出10000元,可用余额22394.14元。", 15, 32, day=7)
    assert r["transaction"]["is_transfer"] is True


def test_a_phone_can_send_its_popup_trace_to_be_read_later(client):
    from app.database import SessionLocal
    from app import models
    assert client.post("/diag/popup", json={"device": "abcdef123", "lines": ["11-25 23:51:22 notice alipay", "11-25 23:51:23 show 111.34"]}).json() == {"ok": True}
    db = SessionLocal()
    rows = db.query(models.DeviceLog).order_by(models.DeviceLog.id).all()
    db.close()
    assert [r.text for r in rows][-2:] == ["11-25 23:51:22 notice alipay", "11-25 23:51:23 show 111.34"] and rows[-1].device == "abcdef12"


def _split_basket(client, bank_first: bool):
    ali = lambda title, text, m: client.post("/ingest", json={"source": "com.eg.android.AlipayGphone", "title": title, "text": text, "posted_at_ms": ms(2026, 10, 6, 14, m)}).json()
    bank = lambda: _sms(client, "【建设银行】您账户1234于10月6日14:58向支付宝-苏州湖远宠物用品有限公司支出445.93元,可用余额900元。", 14, 58)
    if bank_first:
        bank()
    ali("你的亲情卡剩余800.00元", "M***Y（**怡）使用你赠送的亲情卡消费174.52元", 58)
    ali("你的亲情卡剩余800.00元", "M***Y（**怡）使用你赠送的亲情卡消费271.41元", 58)
    if not bank_first:
        bank()
    ali("交易提醒", "你收到一笔271.41元退款,点此查看账单详情!", 59)
    _sms(client, "【建设银行】支付宝于10月6日14:58向您账户1234消费退货存入271.41元,可用余额1171.41元。", 14, 59)


def _spent(client) -> float:
    rows = client.get("/transactions", params={"limit": 50}).json()
    return sum(float(t["amount"]) for t in rows if t["tx_type"] == "expense" and not t["is_transfer"])


def test_one_bank_deduction_announced_as_several_alipay_orders_counts_once_bank_sms_last(client):
    _split_basket(client, bank_first=False)
    rows = client.get("/transactions", params={"limit": 50, "kind": "transfer"}).json()
    assert [t for t in rows if t["amount"] == "445.93"][0]["is_transfer"] is True        # the bank line is set aside
    assert abs(_spent(client) - (174.52 + 271.41)) < 0.001                                # the orders are the record (271.41 comes back as a refund)


def test_one_bank_deduction_announced_as_several_alipay_orders_counts_once_bank_sms_first(client):
    _split_basket(client, bank_first=True)
    rows = client.get("/transactions", params={"limit": 50, "kind": "transfer"}).json()
    assert [t for t in rows if t["amount"] == "445.93"][0]["is_transfer"] is True
    assert abs(_spent(client) - (174.52 + 271.41)) < 0.001


def test_a_bank_deduction_that_no_orders_add_up_to_is_left_alone(client):
    ali = lambda title, text, m: client.post("/ingest", json={"source": "com.eg.android.AlipayGphone", "title": title, "text": text, "posted_at_ms": ms(2026, 10, 6, 14, m)}).json()
    ali("你的亲情卡剩余800.00元", "M***Y（**怡）使用你赠送的亲情卡消费174.52元", 58)
    _sms(client, "【建设银行】您账户1234于10月6日14:58向支付宝-某店支出500.00元,可用余额900元。", 14, 58)
    rows = client.get("/transactions", params={"limit": 50}).json()
    assert [t for t in rows if t["amount"] == "500.00"][0]["is_transfer"] is False


def test_orders_already_set_aside_as_wallet_only_count_again_when_their_sum_matches_a_bank_deduction(client):
    from app import maintenance, models
    from app.database import SessionLocal
    ali = lambda title, text, m: client.post("/ingest", json={"source": "com.eg.android.AlipayGphone", "title": title, "text": text, "posted_at_ms": ms(2026, 10, 6, 14, m)}).json()
    ali("你的亲情卡剩余800.00元", "M***Y（**怡）使用你赠送的亲情卡消费174.52元", 58)
    ali("你的亲情卡剩余800.00元", "M***Y（**怡）使用你赠送的亲情卡消费271.41元", 58)
    db = SessionLocal()
    for t in db.query(models.Transaction).filter(models.Transaction.amount.in_([174.52, 271.41])):
        t.is_transfer, t.note = True, maintenance.WALLET_ONLY_NOTE          # what the 30-minute sweep did before the bank line existed
    db.commit(); db.close()
    _sms(client, "【建设银行】您账户1234于10月6日14:58向支付宝-苏州湖远宠物用品有限公司支出445.93元,可用余额900元。", 14, 58)
    rows = {t["amount"]: t for t in client.get("/transactions", params={"limit": 50}).json()}
    assert rows["174.52"]["is_transfer"] is False and rows["271.41"]["is_transfer"] is False
    assert "445.93" not in rows
    assert client.get("/transactions", params={"limit": 50, "kind": "transfer"}).json()[0]["amount"] == "445.93"


def test_part_refunds_filed_against_the_bank_deduction_move_to_the_order_they_returned(client):
    from app import maintenance, models
    from app.database import SessionLocal
    ali = lambda title, text, m: client.post("/ingest", json={"source": "com.eg.android.AlipayGphone", "title": title, "text": text, "posted_at_ms": ms(2026, 10, 6, 14, m)}).json()
    ali("你的亲情卡剩余800.00元", "M***Y（**怡）使用你赠送的亲情卡消费273.87元", 58)
    ali("你的亲情卡剩余800.00元", "M***Y（**怡）使用你赠送的亲情卡消费131.34元", 58)
    _sms(client, "【建设银行】您账户1234于10月6日14:58向支付宝-某店支出405.21元,可用余额900元。", 14, 58)
    with SessionLocal() as db:
        by = {str(t.amount): t for t in db.query(models.Transaction).all()}
        bank, big = by["405.21"], by["273.87"]
        assert bank.is_transfer and not big.is_transfer
        for amt in ("164.66", "109.21"):
            db.add(models.Transaction(ledger_id=bank.ledger_id, user_id=bank.user_id, tx_type=models.TxType.income, amount=amt, is_refund=True,
                                      refund_of_id=bank.id, occurred_at=bank.occurred_at, source=models.TxSource.notification, sources="alipay", merchant="某店"))
        bank.is_transfer, bank.note, bank.needs_review = False, None, False          # as it was before the rule existed
        for t in db.query(models.Transaction).filter(models.Transaction.amount.in_([273.87, 131.34])):
            t.sources = "alipay"
        db.commit()
        maintenance.reconcile_split_payments(db, hours=24 * 3650)
        refunds = db.query(models.Transaction).filter(models.Transaction.is_refund.is_(True)).all()
        assert sorted(r.refund_of_id for r in refunds) == [big.id, big.id]


def test_a_bank_line_set_aside_for_split_orders_is_left_out_of_the_plain_list_but_still_findable(client):
    _split_basket(client, bank_first=False)
    plain = client.get("/transactions", params={"limit": 50}).json()
    assert not any(t["amount"] == "445.93" for t in plain) and any(t["amount"] == "174.52" for t in plain)
    assert any(t["amount"] == "445.93" for t in client.get("/transactions", params={"limit": 50, "kind": "transfer"}).json())
    assert any(t["amount"] == "445.93" for t in client.get("/transactions", params={"limit": 50, "q": "湖远"}).json())


def _basket_ali(client, text, h, m, title="你的亲情卡剩余800.00元"):
    return client.post("/ingest", json={"source": "com.eg.android.AlipayGphone", "title": title, "text": text, "posted_at_ms": ms(2026, 10, 6, h, m)}).json()


def _basket_list(client, **kw):
    return client.get("/transactions", params={"limit": 100, **kw}).json()


def _asides(client):
    return sorted(t["amount"] for t in _basket_list(client, kind="transfer") if t["is_transfer"] and (t["note"] or "").startswith("一次付款"))


def _counted(client):
    return sorted(t["amount"] for t in _basket_list(client) if t["tx_type"] == "expense" and not t["is_transfer"])


def test_a_basket_split_into_three_and_four_shops_is_put_together(client):
    for h, shops in ((10, ["50.10", "20.20", "30.30"]), (11, ["10.01", "20.02", "30.03", "40.04"])):
        for a in shops:
            _basket_ali(client, f"M***Y（**怡）使用你赠送的亲情卡消费{a}元", h, 5)
        total = sum(float(a) for a in shops)
        _sms(client, f"【建设银行】您账户1234于10月6日{h}:05向支付宝-某店支出{total:.2f}元,可用余额900元。", h, 5)
    assert sorted(_asides(client)) == ["100.10", "100.60"]
    assert _counted(client) == sorted(["50.10", "20.20", "30.30", "10.01", "20.02", "30.03", "40.04"])


def test_two_baskets_placed_back_to_back_are_each_put_together_whatever_order_things_arrive_in(client):
    # first basket: two shops (174.52 + 271.41 = 445.93); right after, a second one: two shops (30.00 + 20.50 = 50.50)
    _basket_ali(client, "M***Y（**怡）使用你赠送的亲情卡消费174.52元", 14, 58)
    _basket_ali(client, "M***Y（**怡）使用你赠送的亲情卡消费271.41元", 14, 58)
    _basket_ali(client, "M***Y（**怡）使用你赠送的亲情卡消费30.00元", 15, 1)
    _sms(client, "【建设银行】您账户1234于10月6日14:58向支付宝-某店支出445.93元,可用余额900元。", 14, 58)
    _basket_ali(client, "M***Y（**怡）使用你赠送的亲情卡消费20.50元", 15, 1)
    _sms(client, "【建设银行】您账户1234于10月6日15:01向支付宝-另一家支出50.50元,可用余额850元。", 15, 1)
    assert _asides(client) == ["445.93", "50.50"]
    assert _counted(client) == sorted(["174.52", "271.41", "30.00", "20.50"])


def test_a_basket_and_then_a_single_order_right_after(client):
    _basket_ali(client, "M***Y（**怡）使用你赠送的亲情卡消费174.52元", 14, 58)
    _basket_ali(client, "M***Y（**怡）使用你赠送的亲情卡消费271.41元", 14, 58)
    _basket_ali(client, "M***Y（**怡）使用你赠送的亲情卡消费12.34元", 15, 0)
    _sms(client, "【建设银行】您账户1234于10月6日15:00向支付宝-某店支出12.34元,可用余额900元。", 15, 0)
    _sms(client, "【建设银行】您账户1234于10月6日14:58向支付宝-某店支出445.93元,可用余额850元。", 14, 58)
    assert _asides(client) == ["445.93"]
    assert _counted(client) == sorted(["174.52", "271.41", "12.34"])


def test_when_one_orders_notice_never_arrives_the_bank_line_still_counts_the_whole_amount(client):
    _basket_ali(client, "M***Y（**怡）使用你赠送的亲情卡消费174.52元", 14, 58)
    _sms(client, "【建设银行】您账户1234于10月6日14:58向支付宝-某店支出445.93元,可用余额900元。", 14, 58)
    assert _asides(client) == []
    assert "445.93" in _counted(client)


def _repeat_of_one_shop(client, order):
    # a basket of two shops (174.52 + 271.41, one bank deduction 445.93) and, minutes later, one more order of exactly 174.52
    # (its own bank deduction 174.52). Both phones announce each payment; the notices of the repeat read word for word like the first.
    def pair(text_his, text_her, h, m, s, k):
        _ali(client, text_his, h, m, s, device="his", key=f"k{k}a")
        _ali(client, text_her, h, m, s + 1, device="her", key=f"k{k}b")
    pair("M***Y（**怡）使用你赠送的亲情卡消费174.52元", "你有一笔174.52元的支出，点此查看详情。", 14, 58, 22, 1)
    pair("M***Y（**怡）使用你赠送的亲情卡消费271.41元", "你有一笔271.41元的支出，点此查看详情。", 14, 58, 23, 2)
    bank1 = lambda: _sms(client, "【建设银行】您账户1234于10月24日14:58向支付宝-某店支出445.93元,可用余额900元。", 14, 58, day=24)
    bank2 = lambda: _sms(client, "【建设银行】您账户1234于10月24日15:03向支付宝-某店支出174.52元,可用余额725.48元。", 15, 3, day=24)
    if order == "bank1_first":
        bank1()
    pair("M***Y（**怡）使用你赠送的亲情卡消费174.52元", "你有一笔174.52元的支出，点此查看详情。", 15, 3, 10, 3)
    if order == "bank1_first":
        bank2()
    elif order == "bank2_first":
        bank2(); bank1()
    else:
        bank1(); bank2()


def _day24(client):
    return [t for t in client.get("/transactions", params={"limit": 100}).json() if t["occurred_at"].startswith("2026-10-24")]


def test_a_repeat_order_of_the_same_amount_as_one_split_part_is_still_told_apart_bank_sms_in_order(client):
    _repeat_of_one_shop(client, "in_order")
    spent = sorted(t["amount"] for t in _day24(client) if t["tx_type"] == "expense" and not t["is_transfer"])
    assert spent == ["174.52", "174.52", "271.41"]


def test_a_repeat_order_of_the_same_amount_as_one_split_part_is_still_told_apart_repeat_bank_first(client):
    _repeat_of_one_shop(client, "bank2_first")
    spent = sorted(t["amount"] for t in _day24(client) if t["tx_type"] == "expense" and not t["is_transfer"])
    assert spent == ["174.52", "174.52", "271.41"]


def test_a_repeat_order_of_the_same_amount_as_one_split_part_is_still_told_apart_basket_bank_before_the_repeat(client):
    _repeat_of_one_shop(client, "bank1_first")
    spent = sorted(t["amount"] for t in _day24(client) if t["tx_type"] == "expense" and not t["is_transfer"])
    assert spent == ["174.52", "174.52", "271.41"]


def test_wifes_icbc_and_ccb_cards_are_recognised(client):
    r = _sms(client, "您尾号6068卡12月9日20:23收入(马方怡支付宝余额提现支付宝)359.20元,余额359.20元。【工商银行】", 20, 23, day=9)
    assert r["status"] == "created"
    assert r["transaction"]["account_hint"] == "工商银行6068"
    assert r["transaction"]["is_transfer"] is True          # her own Alipay money landing on her own card
    r = _sms(client, "【建设银行】您尾号4298的储蓄卡账户12月9日20:17入账人民币0.13元,活期余额14626.91元。", 20, 17, day=9)
    assert r["status"] == "created"
    assert r["transaction"]["account_hint"] == "建设银行4298"
    by = {a["name"]: float(a["balance"]) for a in client.get("/accounts").json()["accounts"]}
    assert by["工商银行6068"] == 359.20 and by["建设银行4298"] == 14626.91


def test_wallet_to_card_notice_is_not_income(client):
    r = client.post("/ingest", json={"source": "com.eg.android.AlipayGphone", "title": "余额宝转出到卡成功",
                                     "text": "余额宝转出到卡0.13元成功，本次余额宝快速到账服务由中信银行提供",
                                     "posted_at_ms": ms(2026, 10, 6, 20, 17)}).json()
    assert r["status"] == "ignored"
    assert not looks_financial("余额宝转出到卡成功 余额宝转出到卡0.13元成功")


def test_real_icbc_and_ccb_texts_from_her_phone(client):
    r = _sms(client, "尾号6068卡12月9日20:23收入(马方怡支付宝余额提现支付宝)359.20元，余额359.20元。【工商银行】", 20, 23, day=9)
    assert r["transaction"]["account_hint"] == "工商银行6068" and r["transaction"]["is_transfer"] is True
    r = _sms(client, "【建设银行】蚂蚁（杭州）基金销售有限公司于12月9日20:17向您账户4298银联入账存入0.13元,可用余额14626.91元。", 20, 17, day=9)
    assert r["transaction"]["account_hint"] == "建设银行4298" and r["transaction"]["is_transfer"] is True
