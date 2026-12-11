import os
import re
from typing import Tuple

import aiohttp


async def redeem_truemoney_voucher(voucher_url: str) -> Tuple[bool, float, str]:
    raw = voucher_url.strip()
    use_mock = os.getenv("USE_MOCK_API", "false").lower() == "true"
    phone = os.getenv("TRUEMONEY_PHONE", "").strip()

    if use_mock and raw.upper().startswith("TEST"):
        try:
            amount = float(raw[4:])
        except ValueError:
            amount = 100.0
        return True, amount, f"เติมเงินทดสอบสำเร็จ +{amount:,.2f} บาท"

    if not phone:
        return False, 0.0, "ยังไม่ได้ตั้งค่าเบอร์รับเงิน TRUEMONEY_PHONE ในไฟล์ .env"

    match = re.search(r"v=([a-zA-Z0-9]+)", raw)
    voucher_hash = match.group(1) if match else raw
    if not re.fullmatch(r"[a-zA-Z0-9]{10,40}", voucher_hash):
        return False, 0.0, "รูปแบบลิงก์ซองอั่งเปาไม่ถูกต้อง"

    url = f"https://gift.truemoney.com/campaign/vouchers/{voucher_hash}/redeem"
    payload = {"mobile": phone, "voucher_hash": voucher_hash}
    headers = {
        "Content-Type": "application/json",
        "User-Agent": "Mozilla/5.0",
    }

    timeout = aiohttp.ClientTimeout(total=15)
    try:
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.post(url, json=payload, headers=headers) as resp:
                data = await resp.json(content_type=None)
    except Exception as exc:
        return False, 0.0, f"เชื่อมต่อระบบซองอั่งเปาไม่สำเร็จ ({type(exc).__name__})"

    status = (data.get("status") or {}).get("code")
    if status == "SUCCESS":
        amount = float(data["data"]["my_ticket"]["amount_baht"])
        return True, amount, f"รับซองอั่งเปาสำเร็จ +{amount:,.2f} บาท"

    msg = (data.get("status") or {}).get("message") or "ซองอั่งเปาถูกใช้แล้วหรือไม่ถูกต้อง"
    return False, 0.0, msg


async def verify_slipok_qr(qr_payload: str) -> Tuple[bool, float, str]:
    raw = qr_payload.strip()
    use_mock = os.getenv("USE_MOCK_API", "false").lower() == "true"
    branch_id = os.getenv("SLIPOK_BRANCH_ID", "").strip()
    api_key = os.getenv("SLIPOK_API_KEY", "").strip()

    if use_mock and raw.upper().startswith("TEST"):
        try:
            amount = float(raw[4:])
        except ValueError:
            amount = 100.0
        return True, amount, f"ตรวจสลิปทดสอบสำเร็จ +{amount:,.2f} บาท"

    if not branch_id or not api_key:
        return False, 0.0, "ยังไม่ได้ตั้งค่า SLIPOK_BRANCH_ID / SLIPOK_API_KEY ในไฟล์ .env"

    url = f"https://api.slipok.com/api/line/apikey/{branch_id}"
    headers = {
        "x-authorization": api_key,
        "Content-Type": "application/json",
    }
    payload = {"data": raw, "log": True}

    timeout = aiohttp.ClientTimeout(total=15)
    try:
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.post(url, json=payload, headers=headers) as resp:
                result = await resp.json(content_type=None)
    except Exception as exc:
        return False, 0.0, f"เชื่อมต่อ SlipOK ไม่สำเร็จ ({type(exc).__name__})"

    if result.get("success") and (result.get("data") or {}).get("success"):
        amount = float(result["data"]["amount"])
        return True, amount, f"ตรวจสอบสลิปสำเร็จ +{amount:,.2f} บาท"

    msg = result.get("message") or "สลิปไม่ถูกต้องหรือถูกใช้งานไปแล้ว"
    return False, 0.0, msg
