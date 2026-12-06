import re
import json
import time
import io
import queue
import threading
import urllib3
import requests
from requests.adapters import HTTPAdapter
import ddddocr
from PIL import Image
from bs4 import BeautifulSoup
from fastapi import FastAPI, Query
from fastapi.responses import JSONResponse

# Pillow 10+ এ Image.ANTIALIAS রিমুভ হওয়ার বাগ ফিক্স
if not hasattr(Image, "ANTIALIAS"):
    Image.ANTIALIAS = Image.Resampling.LANCZOS

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)


class PrettyJSONResponse(JSONResponse):
    def render(self, content) -> bytes:
        return json.dumps(
            content,
            ensure_ascii=False,
            allow_nan=False,
            indent=4,
            separators=(", ", ": "),
        ).encode("utf-8")


app = FastAPI(
    title="NID Address Lookup API",
    default_response_class=PrettyJSONResponse,
)

# র‍্যামে একবারই ddddocr লোড হবে
ocr = ddddocr.DdddOcr(show_ad=False, beta=True)
try:
    ocr.set_ranges(6)  # শুধু 0-9, a-z, A-Z
except Exception:
    pass

BASE_URL = "https://services.nidw.gov.bd/nid-pub"
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)

# সেশন পুল ও রেজাল্ট ক্যাশ কনফিগারেশন
SESSION_TTL = 600        # সেশন ও CSRF ১০ মিনিট ক্যাশে থাকবে
RESULT_CACHE_TTL = 1800  # একই NID রেজাল্ট ৩০ মিনিট ক্যাশে থাকবে
MAX_POOL_SIZE = 3        # একসাথে সর্বোচ্চ ৩টি প্রি-ওয়ার্মড সেশন

session_pool: queue.Queue = queue.Queue(maxsize=MAX_POOL_SIZE)
result_cache: dict = {}
cache_lock = threading.Lock()

DISTRICT_TO_DIVISION = {
    "ঢাকা": "ঢাকা", "গাজীপুর": "ঢাকা", "নারায়ণগঞ্জ": "ঢাকা", "মানিকগঞ্জ": "ঢাকা",
    "মুন্সীগঞ্জ": "ঢাকা", "নরসিংদী": "ঢাকা", "টাঙ্গাইল": "ঢাকা", "ফরিদপুর": "ঢাকা",
    "গোপালগঞ্জ": "ঢাকা", "মাদারীপুর": "ঢাকা", "শরীয়তপুর": "ঢাকা", "রাজবাড়ী": "ঢাকা",
    "চট্টগ্রাম": "চট্টগ্রাম", "কুমিল্লা": "চট্টগ্রাম", "ফেনী": "চট্টগ্রাম",
    "ব্রাহ্মণবাড়িয়া": "চট্টগ্রাম", "রাঙ্গামাটি": "চট্টগ্রাম", "নোয়াখালী": "চট্টগ্রাম",
    "চাঁদপুর": "চট্টগ্রাম", "লক্ষ্মীপুর": "চট্টগ্রাম", "কক্সবাজার": "চট্টগ্রাম",
    "খাগড়াছড়ি": "চট্টগ্রাম", "বান্দরবান": "চট্টগ্রাম",
    "রাজশাহী": "রাজশাহী", "নাটোর": "রাজশাহী", "নওগাঁ": "রাজশাহী",
    "চাঁপাইনবাবগঞ্জ": "রাজশাহী", "পাবনা": "রাজশাহী", "সিরাজগঞ্জ": "রাজশাহী",
    "বগুড়া": "রাজশাহী", "জয়পুরহাট": "রাজশাহী",
    "খুলনা": "খুলনা", "বাগেরহাট": "খুলনা", "সাতক্ষীরা": "খুলনা", "যশোর": "খুলনা",
    "চুয়াডাঙ্গা": "খুলনা", "কুষ্টিয়া": "খুলনা", "মেহেরপুর": "খুলনা",
    "মাগুরা": "খুলনা", "ঝিনাইদহ": "খুলনা", "নড়াইল": "খুলনা",
    "বরিশাল": "বরিশাল", "পটুয়াখালী": "বরিশাল", "ভোলা": "বরিশাল",
    "পিরোজপুর": "বরিশাল", "বরগুনা": "বরিশাল", "ঝালকাঠি": "বরিশাল",
    "সিলেট": "সিলেট", "মৌলভীবাজার": "সিলেট", "হবিগঞ্জ": "সিলেট", "সুনামগঞ্জ": "সিলেট",
    "রংপুর": "রংপুর", "দিনাজপুর": "রংপুর", "গাইবান্ধা": "রংপুর", "কুড়িগ্রাম": "রংপুর",
    "নীলফামারী": "রংপুর", "লালমনিরহাট": "রংপুর", "ঠাকুরগাঁও": "রংপুর", "পঞ্চগড়": "রংপুর",
    "ময়মনসিংহ": "ময়মনসিংহ", "নেত্রকোণা": "ময়মনসিংহ", "জামালপুর": "ময়মনসিংহ", "শেরপুর": "ময়মনসিংহ",
}


def extract_csrf(html: str) -> str:
    match = re.search(r'<meta[^>]+name=["\']_csrf["\'][^>]+content=["\']([^"\']+)["\']', html, re.I)
    if not match:
        match = re.search(r'<meta[^>]+content=["\']([^"\']+)["\'][^>]+name=["\']_csrf["\']', html, re.I)
    return match.group(1).strip() if match else ""


def create_fresh_session():
    """নতুন HTTP Keep-Alive সেশন তৈরি ও CSRF টোকেন সংগ্রহ"""
    session = requests.Session()
    adapter = HTTPAdapter(pool_connections=5, pool_maxsize=5)
    session.mount("https://", adapter)
    session.headers.update({
        "User-Agent": USER_AGENT,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/webp,*/*;q=0.8",
        "Accept-Language": "bn-BD,bn;q=0.9,en-US;q=0.8,en;q=0.7",
        "Connection": "keep-alive",
    })

    csrf_token = ""
    last_status = 0

    for path in ["/card-status", "/"]:
        r = session.get(f"{BASE_URL}{path}", verify=False, timeout=10)
        last_status = r.status_code
        token = extract_csrf(r.text)
        if token:
            csrf_token = token
            if path == "/":
                r2 = session.get(
                    f"{BASE_URL}/card-status",
                    headers={"Referer": f"{BASE_URL}/"},
                    verify=False,
                    timeout=10,
                )
                token2 = extract_csrf(r2.text)
                if token2:
                    csrf_token = token2
            break

    return session, csrf_token, last_status


def acquire_session():
    """পুল থেকে একটি ভ্যালিড সেশন নেওয়া, না থাকলে নতুন তৈরি করা"""
    now = time.time()
    while not session_pool.empty():
        try:
            sess, token, created_at = session_pool.get_nowait()
            if (now - created_at) < SESSION_TTL and token:
                return sess, token, 200, True  # True = ক্যাশড সেশন
            sess.close()
        except queue.Empty:
            break

    sess, token, status = create_fresh_session()
    return sess, token, status, False


def release_session(sess, token, created_at):
    """কাজ শেষে সেশনটি আবার পুলে ফেরত রাখা"""
    if token and (time.time() - created_at) < SESSION_TTL:
        try:
            session_pool.put_nowait((sess, token, created_at))
            return
        except queue.Full:
            pass
    sess.close()


def prewarm_worker():
    """সার্ভার স্টার্ট হলে ব্যাকগ্রাউন্ডে ১টি সেশন রেডি করে রাখা"""
    try:
        sess, token, _ = create_fresh_session()
        if token:
            release_session(sess, token, time.time())
    except Exception:
        pass


@app.on_event("startup")
def startup_event():
    threading.Thread(target=prewarm_worker, daemon=True).start()


def solve_captcha_bytes(image_bytes: bytes) -> str:
    img = Image.open(io.BytesIO(image_bytes)).convert("RGBA")
    bg = Image.new("RGBA", img.size, (255, 255, 255, 255))
    combined = Image.alpha_composite(bg, img).convert("RGB")
    buf = io.BytesIO()
    combined.save(buf, format="PNG")
    raw_text = ocr.classification(buf.getvalue())
    return re.sub(r"[^a-zA-Z0-9]", "", raw_text.strip())


def parse_address_html(html: str, nid: str) -> dict:
    if not html:
        return {"success": False, "message": "সার্ভার থেকে কোনো তথ্য পাওয়া যায়নি"}

    soup = BeautifulSoup(html, "html.parser")
    data = {
        "status": "", "box_id": "", "comp_id": "",
        "district": "", "upozila": "", "voter_area": "", "contact_address": ""
    }

    for row in soup.select("table tr"):
        cells = row.find_all("td")
        if len(cells) >= 6:
            data["status"] = cells[0].get_text(strip=True)
            data["box_id"] = cells[1].get_text(strip=True)
            data["comp_id"] = cells[2].get_text(strip=True)
            data["district"] = cells[3].get_text(strip=True)
            data["upozila"] = cells[4].get_text(strip=True)
            data["voter_area"] = cells[5].get_text(strip=True)
            data["contact_address"] = cells[6].get_text(strip=True) if len(cells) >= 7 else ""
            break

    for k, v in data.items():
        v = re.sub(r"(N/A|Complete|\r|\n|\t)", " ", v)
        data[k] = re.sub(r"\s+", " ", v).strip()

    holding = ""
    village = data["voter_area"]

    if village:
        m_hold = re.search(r"বাসা/হোল্ডিং\s*:?\s*([^,]+)", village)
        if m_hold:
            holding = m_hold.group(1).strip()

        m_vill = re.search(r"গ্রাম/রাস্তা\s*:?\s*([^,]+)", village)
        if m_vill:
            village = m_vill.group(1).strip()
        else:
            village = re.sub(r"বাসা/হোল্ডিং\s*:?\s*[^,]+,?\s*", "", village)
            village = re.sub(r"মৌজা/মহল্লা\s*:?\s*[^,]+,?\s*", "", village).strip()

    division = DISTRICT_TO_DIVISION.get(data["district"], "")

    addr_parts = []
    if holding:
        addr_parts.append(f"বাসা/হোল্ডিং: {holding}")
    if village:
        addr_parts.append(f"গ্রাম/রাস্তা: {village}")
    if data["upozila"]:
        addr_parts.append(f"উপজেলা/থানা: {data['upozila']}")
    if data["district"]:
        addr_parts.append(f"জেলা: {data['district']}")
    if division:
        addr_parts.append(f"বিভাগ: {division}")

    formatted_address = ", ".join(addr_parts)

    return {
        "success": True,
        "message": "ঠিকানা সফলভাবে সংগ্রহ করা হয়েছে",
        "data": {
            "nid": nid,
            "holding": holding,
            "village": village,
            "upozila": data["upozila"],
            "district": data["district"],
            "division": division,
            "address": formatted_address,
            "presentAddress": formatted_address,
            "permanentAddress": formatted_address,
            "raw_area": data["voter_area"],
            "contact_address": data["contact_address"],
        },
    }


@app.get("/health")
def health():
    # হেলথ পিংয়ের সময় পুল খালি থাকলে ব্যাকগ্রাউন্ডে ১টি সেশন প্রি-ওয়ার্ম করে রাখবে
    if session_pool.empty():
        threading.Thread(target=prewarm_worker, daemon=True).start()
    return {"status": "ok", "warm_sessions": session_pool.qsize()}


@app.get("/")
def lookup_nid(
    nid: str = Query(default="", description="NID Number"),
    dob: str = Query(default="", description="YYYY-MM-DD"),
    debug: int = Query(default=0, description="1 দিলে বিস্তারিত ডিবাগ লগ দেখাবে"),
):
    start_time = time.time()
    nid = nid.strip()
    dob = dob.strip()

    if not nid or not dob:
        return PrettyJSONResponse({
            "success": False,
            "message": "NID এবং DOB (YYYY-MM-DD) দেওয়া আবশ্যক",
            "usage": "/?nid=1234567890&dob=1995-05-20",
        })

    parts = dob.split("-")
    if len(parts) != 3:
        return PrettyJSONResponse({
            "success": False,
            "message": "জন্মতারিখের ফরম্যাট সঠিক নয়। সঠিক ফরম্যাট: YYYY-MM-DD",
        })

    year, month, day = parts[0], f"{int(parts[1]):02d}", f"{int(parts[2]):02d}"
    cache_key = f"{nid}_{year}-{month}-{day}"

    # ১. রেজাল্ট ক্যাশ চেক (থাকলে ০.০১ সেকেন্ডে রেসপন্স)
    with cache_lock:
        cached = result_cache.get(cache_key)
        if cached and (time.time() - cached["ts"]) < RESULT_CACHE_TTL:
            resp = dict(cached["payload"])
            resp["cached"] = True
            resp["elapsed_sec"] = round(time.time() - start_time, 3)
            return PrettyJSONResponse(resp)

    # ২. পুল থেকে সেশন ও CSRF সংগ্রহ
    try:
        session, csrf_token, last_status, from_pool = acquire_session()
        session_created_at = time.time()
    except requests.RequestException as e:
        return PrettyJSONResponse({
            "success": False,
            "message": f"NID সার্ভারের সাথে সংযোগ ব্যর্থ: {str(e)}",
        })

    if not csrf_token:
        session.close()
        return PrettyJSONResponse({
            "success": False,
            "message": f"CSRF টোকেন সংগ্রহ ব্যর্থ! (HTTP: {last_status})",
        })

    debug_logs = []
    session_valid = True

    try:
        for attempt in range(1, 5):
            try:
                ms = int(time.time() * 1000)
                cap_res = session.get(
                    f"{BASE_URL}/captcha/?t={ms}",
                    headers={"Referer": f"{BASE_URL}/card-status"},
                    verify=False,
                    timeout=8,
                )
                if cap_res.status_code != 200 or len(cap_res.content) < 100:
                    debug_logs.append({"attempt": attempt, "step": "captcha_dl", "status": cap_res.status_code})
                    continue

                captcha_text = solve_captcha_bytes(cap_res.content)
                if not (4 <= len(captcha_text) <= 7):
                    debug_logs.append({"attempt": attempt, "step": "ocr_len", "ocr_text": captcha_text})
                    continue

                val_res = session.post(
                    f"{BASE_URL}/card-status/validate",
                    data={
                        "nid": nid,
                        "day": day,
                        "month": month,
                        "year": year,
                        "captcha": captcha_text,
                    },
                    headers={
                        "X-CSRF-TOKEN": csrf_token,
                        "X-Requested-With": "XMLHttpRequest",
                        "Origin": "https://services.nidw.gov.bd",
                        "Referer": f"{BASE_URL}/card-status",
                        "Accept": "application/json, text/javascript, */*; q=0.01",
                    },
                    verify=False,
                    timeout=10,
                )

                # ক্যাশড সেশন এক্সপায়ার হলে (403/500) সাথে সাথে রিফ্রেশ করে রিট্রাই
                if val_res.status_code in (403, 500) and from_pool:
                    session.close()
                    session, csrf_token, _, = create_fresh_session()
                    session_created_at = time.time()
                    from_pool = False
                    if not csrf_token:
                        session_valid = False
                        break
                    continue

                try:
                    result = val_res.json()
                except ValueError:
                    debug_logs.append({
                        "attempt": attempt,
                        "step": "validate_non_json",
                        "http_code": val_res.status_code,
                        "ocr_text": captcha_text,
                    })
                    continue

                if result.get("status") == "SUCCESS" and result.get("success", {}).get("template"):
                    template_url = result["success"]["template"]
                    sep = "&" if "?" in template_url else "?"
                    detail_res = session.get(
                        f"{BASE_URL}{template_url}{sep}t={int(time.time() * 1000)}",
                        headers={
                            "X-CSRF-TOKEN": csrf_token,
                            "X-Requested-With": "XMLHttpRequest",
                            "Referer": f"{BASE_URL}/card-status",
                        },
                        verify=False,
                        timeout=10,
                    )
                    parsed = parse_address_html(detail_res.text, nid)
                    if parsed.get("success"):
                        with cache_lock:
                            # মেমোরি সেফ রাখতে সর্বোচ্চ ৫০০টি রেজাল্ট ক্যাশে রাখা
                            if len(result_cache) > 500:
                                result_cache.clear()
                            result_cache[cache_key] = {"ts": time.time(), "payload": parsed}

                    out = dict(parsed)
                    out["cached"] = False
                    out["session_reused"] = from_pool
                    out["elapsed_sec"] = round(time.time() - start_time, 2)
                    return PrettyJSONResponse(out)

                err_msg = result.get("error", "")
                debug_logs.append({
                    "attempt": attempt,
                    "ocr_text": captcha_text,
                    "server_response": result,
                })

                if err_msg and ("ক্যাপচা" not in err_msg) and ("captcha" not in err_msg.lower()):
                    return PrettyJSONResponse({
                        "success": False,
                        "message": err_msg,
                        "elapsed_sec": round(time.time() - start_time, 2),
                    })

            except Exception as e:
                debug_logs.append({"attempt": attempt, "exception": str(e)})
                continue
    finally:
        if session_valid:
            release_session(session, csrf_token, session_created_at)
        else:
            session.close()

    fail_resp = {
        "success": False,
        "message": "ক্যাপচা ভেরিফিকেশন ব্যর্থ হয়েছে, পুনরায় চেষ্টা করুন",
        "elapsed_sec": round(time.time() - start_time, 2),
    }
    if debug == 1:
        fail_resp["debug"] = debug_logs
    return PrettyJSONResponse(fail_resp)
