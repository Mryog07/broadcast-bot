import os
import re
import sys
import json
import uuid
import asyncio
import threading
import urllib.request
import urllib.error
from datetime import datetime, timedelta, timezone
from flask import Flask
from pyrogram import Client, filters, idle
from motor.motor_asyncio import AsyncIOMotorClient

# Render लॉग्स लगेच दिसण्यासाठी stdout बफरिंग बंद करा
try:
    sys.stdout.reconfigure(line_buffering=True)
except Exception:
    pass

# --- 1. Flask वेब सर्व्हर (Keep Alive साठी) ---
web_app = Flask(__name__)

@web_app.route('/')
def keep_alive():
    return "Bot is Active and Running!", 200

def run_flask():
    port = int(os.environ.get("PORT", 10000))
    web_app.run(host="0.0.0.0", port=port)

# --- 2. बेसिक सेटअप, IST वेळ आणि Multi-Admin सपोर्ट ---
IST = timezone(timedelta(hours=5, minutes=30))
BOT_TOKEN = os.environ.get("API_TOKEN")
raw_admins = os.environ.get("ADMIN_ID", "")
ADMIN_IDS = [int(x.strip()) for x in raw_admins.split(",") if x.strip().isdigit()]
MAX_POSTS = 10

app = Client(
    "mtc_unified_bot",
    api_id=int(os.environ.get("API_ID", 30767171)),
    api_hash=os.environ.get("API_HASH", "af363a055e5c68096847d64871c758c5"),
    bot_token=BOT_TOKEN
)

# --- 3. MongoDB कनेक्शन ---
mongo_uri = os.environ.get("MONGO_URI")
mongo_client = AsyncIOMotorClient(mongo_uri)
db = mongo_client.mtc_unified_db
marathi_col = db.marathi_channels
hindi_col = db.hindi_channels
msg_col = db.messages
schedules_col = db.schedules

user_states = {}
channel_titles = {}

def is_admin(message):
    return bool(message.from_user and message.from_user.id in ADMIN_IDS)

def get_col(mode):
    return marathi_col if mode == "marathi" else hindi_col

def mode_label(mode):
    return "मराठी" if mode == "marathi" else "हिंदी"

# --- 4. थेट Telegram Bot API कॉल (Peer id invalid कायमचा बंद) ---
def _bot_api_sync(method, payload):
    url = f"https://api.telegram.org/bot{BOT_TOKEN}/{method}"
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        url, data=data, headers={"Content-Type": "application/json"}
    )
    try:
        with urllib.request.urlopen(req, timeout=25) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        try:
            return json.loads(e.read().decode("utf-8"))
        except Exception:
            return {"ok": False, "description": f"HTTP {e.code}"}
    except Exception as e:
        return {"ok": False, "description": str(e)}

async def bot_api(method, payload):
    return await asyncio.to_thread(_bot_api_sync, method, payload)

async def get_channel_title(ch_id, refresh=False):
    if not refresh and ch_id in channel_titles:
        return channel_titles[ch_id]
    res = await bot_api("getChat", {"chat_id": ch_id})
    if res.get("ok"):
        title = res["result"].get("title") or res["result"].get("username") or "Unknown"
        channel_titles[ch_id] = title
        return title
    return None

async def format_channel_label(ch_id):
    title = await get_channel_title(ch_id)
    if title:
        return f"**{title}** (`{ch_id}`)"
    return f"`{ch_id}`"

async def api_copy_message(chat_id, from_chat_id, message_id):
    payload = {
        "chat_id": chat_id,
        "from_chat_id": from_chat_id,
        "message_id": message_id
    }
    res = await bot_api("copyMessage", payload)
    if not res.get("ok") and res.get("error_code") == 429:
        wait_sec = res.get("parameters", {}).get("retry_after", 3)
        await asyncio.sleep(wait_sec + 1)
        res = await bot_api("copyMessage", payload)

    if res.get("ok"):
        return True, res["result"]["message_id"]
    return False, res.get("description", "अज्ञात एरर")

async def api_delete_message(chat_id, message_id):
    res = await bot_api("deleteMessage", {"chat_id": chat_id, "message_id": message_id})
    return bool(res.get("ok"))

# --- 5. IST वेळ आणि कस्टम चॅनेल ओळखणारे फंक्शन्स ---
def parse_ist_time(text):
    cleaned = text.strip().lower().replace(".", ":")
    match = re.match(r"^(\d{1,2})(?::(\d{2}))?\s*(am|pm)?$", cleaned)
    if not match:
        return None

    hour = int(match.group(1))
    minute = int(match.group(2)) if match.group(2) else 0
    meridiem = match.group(3)

    if minute < 0 or minute > 59:
        return None

    if meridiem:
        if hour < 1 or hour > 12:
            return None
        if meridiem == "pm" and hour != 12:
            hour += 12
        elif meridiem == "am" and hour == 12:
            hour = 0
    else:
        if hour < 0 or hour > 23:
            return None

    now_ist = datetime.now(IST)
    target = now_ist.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if target <= now_ist:
        target += timedelta(days=1)
    return target

def parse_custom_channels(text, saved_channels):
    tokens = [t.strip() for t in re.split(r"[\s,]+", text.strip()) if t.strip()]
    selected = []
    invalid = []
    for t in tokens:
        if re.match(r"^-\d+$", t):
            cid = int(t)
            if cid not in selected:
                selected.append(cid)
        elif t.isdigit():
            idx = int(t)
            if 1 <= idx <= len(saved_channels):
                cid = saved_channels[idx - 1]
                if cid not in selected:
                    selected.append(cid)
            else:
                invalid.append(t)
        else:
            invalid.append(t)
    return selected, invalid

# --- 6. लगेच किंवा शेड्यूल पूर्ण झाल्यावर चालणारे फंक्शन्स ---
async def execute_instant_posts(message, state):
    mode = state["mode"]
    posts = state["posts"]
    channels = state["custom_channels"]

    await message.reply_text(
        f"🚀 **कस्टम ब्रॉडकास्ट सुरू झाले आहे!**\n"
        f"📂 प्रकार: {mode_label(mode)} (कस्टम)\n"
        f"📦 पोस्ट्स: {len(posts)} | 📢 निवडलेले चॅनेल्स: {len(channels)}"
    )

    sent_ids = []
    sent_count = 0
    failed_count = 0
    failed_details = {}

    for post in posts:
        for ch_id in channels:
            ok, result = await api_copy_message(ch_id, post["chat_id"], post["message_id"])
            if ok:
                sent_ids.append([ch_id, result])
                sent_count += 1
            else:
                failed_count += 1
                failed_details[ch_id] = result
                print(f"Custom Broadcast Error ({ch_id}): {result}", flush=True)
            await asyncio.sleep(1.5)

    if sent_ids:
        await msg_col.update_one({"type": mode}, {"$set": {"sent_ids": sent_ids}}, upsert=True)

    report = (
        f"✅ **कस्टम ब्रॉडकास्ट पूर्ण झाले!**\n\n"
        f"📂 प्रकार: {mode_label(mode)} (कस्टम)\n"
        f"📦 पाठवलेल्या पोस्ट्स: {len(posts)}\n"
        f"📤 यशस्वी मेसेजेस: {sent_count}\n"
        f"❌ अयशस्वी: {failed_count}"
    )

    if failed_details:
        report += "\n\n⚠️ **फेल झालेले चॅनेल्स:**\n"
        for cid, reason in failed_details.items():
            label = await format_channel_label(cid)
            report += f"• {label} → {reason}\n"

    await message.reply_text(report)

async def finalize_schedule(message, state):
    mode = state["mode"]
    posts = state["posts"]
    custom_channels = state.get("custom_channels")
    col = get_col(mode)
    ch_count = len(custom_channels) if custom_channels else await col.count_documents({})
    schedule_id = uuid.uuid4().hex[:6].upper()

    doc = {
        "schedule_id": schedule_id,
        "mode": mode,
        "run_at_ts": state["run_at_ts"],
        "display_time": state["display_time"],
        "posts": posts,
        "custom_channels": custom_channels,
        "created_by": message.from_user.id,
        "status": "pending",
        "created_at": datetime.now(IST).strftime("%d %b %Y, %I:%M %p IST")
    }

    try:
        await schedules_col.insert_one(doc)
        type_text = f"{mode_label(mode)} (कस्टम चॅनेल्स)" if custom_channels else mode_label(mode)
        extra_channels = ""
        if custom_channels:
            ch_lines = [f"• {await format_channel_label(cid)}" for cid in custom_channels]
            extra_channels = "\n\n🎯 **निवडलेले चॅनेल्स:**\n" + "\n".join(ch_lines)

        await message.reply_text(
            f"✅ **शेड्यूल यशस्वीरित्या सेट झाले आहे!**\n\n"
            f"🆔 शेड्यूल ID: `{schedule_id}`\n"
            f"📂 प्रकार: {type_text}\n"
            f"⏰ वेळ: **{state['display_time']}**\n"
            f"📦 एकूण पोस्ट्स: {len(posts)}\n"
            f"📢 एकूण चॅनेल्स: {ch_count}{extra_channels}\n\n"
            f"ठरलेल्या वेळेला या सर्व पोस्ट्स आपोआप चॅनेल्सवर पाठवल्या जातील.\n"
            f"*(टीप: शेड्यूल पूर्ण होईपर्यंत या चॅटमधून या पोस्ट्स डिलीट करू नका.)*"
        )
    except Exception as e:
        print(f"Schedule Save Error: {e}", flush=True)
        await message.reply_text("❌ शेड्यूल डेटाबेसमध्ये सेव्ह झाले नाही! कृपया पुन्हा प्रयत्न करा.")

async def process_completed_state(message, state):
    if state.get("instant"):
        await execute_instant_posts(message, state)
    else:
        await finalize_schedule(message, state)

# --- 7. शेड्यूल ब्रॉडकास्ट एक्झिक्युशन ---
async def execute_scheduled_job(job):
    mode = job["mode"]
    posts = job["posts"]
    schedule_id = job["schedule_id"]
    custom_channels = job.get("custom_channels")
    notify_id = job.get("created_by") or (ADMIN_IDS[0] if ADMIN_IDS else None)
    col = get_col(mode)

    channels = custom_channels if custom_channels else [ch["chat_id"] async for ch in col.find({})]
    type_text = f"{mode_label(mode)} (कस्टम)" if custom_channels else mode_label(mode)

    sent_ids = []
    sent_count = 0
    failed_count = 0
    failed_details = {}

    if notify_id:
        try:
            await app.send_message(
                notify_id,
                f"🚀 **शेड्यूल ब्रॉडकास्ट सुरू झाले आहे!**\n"
                f"🆔 ID: `{schedule_id}` | 📂 {type_text}\n"
                f"📦 पोस्ट्स: {len(posts)} | 📢 चॅनेल्स: {len(channels)}"
            )
        except Exception:
            pass

    for post in posts:
        for ch_id in channels:
            ok, result = await api_copy_message(ch_id, post["chat_id"], post["message_id"])
            if ok:
                sent_ids.append([ch_id, result])
                sent_count += 1
            else:
                failed_count += 1
                failed_details[ch_id] = result
                print(f"Schedule Broadcast Error ({ch_id}): {result}", flush=True)
            await asyncio.sleep(1.5)

    if sent_ids:
        await msg_col.update_one({"type": mode}, {"$set": {"sent_ids": sent_ids}}, upsert=True)

    await schedules_col.delete_one({"_id": job["_id"]})

    report = (
        f"✅ **शेड्यूल ब्रॉडकास्ट पूर्ण झाले!**\n\n"
        f"🆔 ID: `{schedule_id}`\n"
        f"📂 प्रकार: {type_text}\n"
        f"📦 पाठवलेल्या पोस्ट्स: {len(posts)}\n"
        f"📤 यशस्वी मेसेजेस: {sent_count}\n"
        f"❌ अयशस्वी: {failed_count}"
    )

    if failed_details:
        report += "\n\n⚠️ **फेल झालेले चॅनेल्स:**\n"
        for cid, reason in failed_details.items():
            label = await format_channel_label(cid)
            report += f"• {label} → {reason}\n"

    if notify_id:
        try:
            await app.send_message(notify_id, report)
        except Exception as e:
            print(f"Admin Notify Error: {e}", flush=True)

# --- 8. बॅकग्राउंड शेड्युलर लूप ---
async def scheduler_loop():
    while True:
        try:
            now_ts = datetime.now(IST).timestamp()
            cursor = schedules_col.find({"run_at_ts": {"$lte": now_ts}, "status": "pending"})
            async for job in cursor:
                res = await schedules_col.update_one(
                    {"_id": job["_id"], "status": "pending"},
                    {"$set": {"status": "running"}}
                )
                if res.modified_count == 1:
                    asyncio.create_task(execute_scheduled_job(job))
        except Exception as e:
            print(f"Scheduler Loop Error: {e}", flush=True)
        await asyncio.sleep(15)

# --- 9. स्टार्ट आणि ID कमांड्स ---
@app.on_message(filters.private & filters.command("id"))
async def show_id(c, m):
    await m.reply_text(f"🆔 तुमचा Telegram User ID:\n`{m.from_user.id}`")

@app.on_message(filters.private & filters.command("start"))
async def start(c, m):
    now_str = datetime.now(IST).strftime("%I:%M %p IST")
    await m.reply_text(
        f"🚀 **MTC Unified Bot सक्रिय आहे!**\n"
        f"🕒 सध्याची वेळ: `{now_str}`\n\n"
        f"**📅 शेड्यूल व कस्टम पोस्ट कमांड्स:**\n"
        f"• `/schedule_marathi` - सर्व मराठी चॅनेल्सवर शेड्यूल\n"
        f"• `/schedule_hindi` - सर्व हिंदी चॅनेल्सवर शेड्यूल\n"
        f"• `/custom_marathi` - निवडलेल्या मराठी चॅनेल्सवर पोस्ट\n"
        f"• `/custom_hindi` - निवडलेल्या हिंदी चॅनेल्सवर पोस्ट\n"
        f"• `/schedules` - सेट केलेले सर्व शेड्यूल पहा\n"
        f"• `/cancel_schedule ID` - शेड्यूल रद्द करा\n\n"
        f"**📢 ब्रॉडकास्ट व चॅनेल कमांड्स:**\n"
        f"• `/broadcast_marathi` / `/broadcast_hindi`\n"
        f"• `/delete_marathi` / `/delete_hindi`\n"
        f"• `/check_marathi` / `/check_hindi` - चॅनेल नाव, ID व स्टेटस\n"
        f"• `/add_marathi ID` / `/add_hindi ID`\n"
        f"• `/remove_marathi ID` / `/remove_hindi ID`\n"
        f"• `/stats_marathi` / `/stats_hindi`\n"
        f"• `/id` - तुमचा User ID पहा"
    )

# --- 10. चॅनेल नाव, ID आणि स्टेटस तपासणे ---
@app.on_message(filters.private & filters.command(["check_marathi", "check_hindi"]))
async def check_channels(c, m):
    if not is_admin(m):
        return

    mode = "marathi" if "marathi" in m.command[0].lower() else "hindi"
    col = get_col(mode)
    channels = [ch["chat_id"] async for ch in col.find({})]

    if not channels:
        return await m.reply_text(f"📭 {mode_label(mode)} मध्ये एकही चॅनेल अ‍ॅड केलेला नाही.")

    status_msg = await m.reply_text("🔍 चॅनेल्सची नावे आणि स्टेटस तपासत आहे...")
    me = c.me or await c.get_me()
    bot_id = me.id
    lines = [f"📋 **{mode_label(mode)} चॅनेल्स यादी आणि स्टेटस ({len(channels)}):**\n"]

    for i, ch_id in enumerate(channels, 1):
        chat_res = await bot_api("getChat", {"chat_id": ch_id})
        if not chat_res.get("ok"):
            reason = chat_res.get("description", "चॅनेल सापडला नाही")
            lines.append(f"**{i}.** 🆔 `{ch_id}`\n   ❌ एरर: {reason}")
            continue

        title = chat_res["result"].get("title", "Unknown")
        channel_titles[ch_id] = title
        mem_res = await bot_api("getChatMember", {"chat_id": ch_id, "user_id": bot_id})
        if mem_res.get("ok"):
            status = mem_res["result"].get("status")
            can_post = mem_res["result"].get("can_post_messages", True)
            if status in ("administrator", "creator") and can_post:
                lines.append(f"**{i}. {title}**\n   🆔 `{ch_id}` | ✅ ओके")
            else:
                lines.append(f"**{i}. {title}**\n   🆔 `{ch_id}` | ⚠️ बॉटला Post परवानगी नाही ({status})")
        else:
            lines.append(f"**{i}. {title}**\n   🆔 `{ch_id}` | ⚠️ स्टेटस: {mem_res.get('description', 'Error')}")

    await status_msg.edit_text("\n".join(lines))

# --- 11. कस्टम चॅनेल पोस्ट (/custom_marathi, /custom_hindi) ---
@app.on_message(filters.private & filters.command(["custom_marathi", "custom_hindi"]))
async def start_custom_post(c, m):
    if not is_admin(m):
        return

    mode = "marathi" if "marathi" in m.command[0].lower() else "hindi"
    col = get_col(mode)
    saved_channels = [ch["chat_id"] async for ch in col.find({})]

    wait_msg = await m.reply_text("📋 चॅनेल्सची यादी लोड करत आहे...")
    lines = [f"🎯 **{mode_label(mode)} कस्टम चॅनेल पोस्ट**\n"]
    if saved_channels:
        for i, ch_id in enumerate(saved_channels, 1):
            title = await get_channel_title(ch_id, refresh=True)
            name = title if title else "नाव मिळाले नाही"
            lines.append(f"**{i}. {name}**\n   🆔 `{ch_id}`")
    else:
        lines.append("*(सध्या एकही चॅनेल सेव्ह नाही, पण तुम्ही थेट चॅनेल ID देऊ शकता.)*")

    lines.append(
        "\nज्या चॅनेल्सवर पोस्ट पाठवायची आहे त्यांचे **नंबर** (उदा. `5, 6`) किंवा "
        "**चॅनेल IDs** (उदा. `-1001234567890, -1009876543210`) पाठवा.\n"
        "*(रद्द करण्यासाठी `/cancel` पाठवा)*"
    )

    user_states[m.from_user.id] = {
        "step": "waiting_channels",
        "mode": mode,
        "saved_channels": saved_channels,
        "allow_instant": True,
        "posts": []
    }
    await wait_msg.edit_text("\n".join(lines))

# --- 12. शेड्यूल सुरू करण्याच्या कमांड्स ---
@app.on_message(filters.private & filters.command(["schedule_marathi", "schedule_hindi"]))
async def start_schedule(c, m):
    if not is_admin(m):
        return

    mode = "marathi" if "marathi" in m.command[0].lower() else "hindi"
    user_id = m.from_user.id

    if len(m.command) > 1:
        time_input = " ".join(m.command[1:])
        target_dt = parse_ist_time(time_input)
        if not target_dt:
            return await m.reply_text(
                "❌ वेळेचा फॉरमॅट चुकीचा आहे!\n"
                "असे लिहा: `10 am`, `9:30 pm` किंवा `14:00`"
            )

        display_time = target_dt.strftime("%d %b %Y, %I:%M %p IST")
        posts = []
        if m.reply_to_message:
            posts.append({"chat_id": m.chat.id, "message_id": m.reply_to_message.id})

        user_states[user_id] = {
            "step": "waiting_posts",
            "mode": mode,
            "run_at_ts": target_dt.timestamp(),
            "display_time": display_time,
            "posts": posts
        }

        extra = f"\n✅ रिप्लाय केलेली पोस्ट 1/{MAX_POSTS} जोडली गेली आहे." if posts else ""
        return await m.reply_text(
            f"⏰ **{mode_label(mode)} शेड्यूल वेळ सेट:** `{display_time}`{extra}\n\n"
            f"आता पोस्ट्स पाठवा (जास्तीत जास्त {MAX_POSTS}).\n"
            f"सगळ्या पोस्ट्स पाठवून झाल्यावर `/done` पाठवा किंवा रद्द करण्यासाठी `/cancel` पाठवा."
        )

    user_states[user_id] = {
        "step": "waiting_time",
        "mode": mode,
        "allow_instant": False,
        "posts": []
    }
    now_str = datetime.now(IST).strftime("%I:%M %p IST")
    await m.reply_text(
        f"⏰ **{mode_label(mode)} पोस्ट्स शेड्यूल करण्यासाठी वेळ सांगा** (Mumbai/Kolkata IST वेळेनुसार):\n\n"
        f"उदाहरण: `10 am`, `10:30 am`, `9 pm` किंवा `21:30`\n"
        f"🕒 सध्याची वेळ: `{now_str}`\n\n"
        f"*(रद्द करण्यासाठी `/cancel` पाठवा)*"
    )

@app.on_message(filters.private & filters.command("done"))
async def schedule_done(c, m):
    if not is_admin(m):
        return

    user_id = m.from_user.id
    state = user_states.get(user_id)
    if not state or state.get("step") != "waiting_posts":
        return await m.reply_text("ℹ️ सध्या कोणतीही शेड्यूल किंवा कस्टम पोस्ट प्रोसेस सुरू नाही.")

    if not state["posts"]:
        return await m.reply_text("❌ तुम्ही अजून एकही पोस्ट पाठवलेली नाही! किमान १ पोस्ट पाठवा किंवा `/cancel` करा.")

    saved_state = user_states.pop(user_id, None)
    if saved_state:
        await process_completed_state(m, saved_state)

@app.on_message(filters.private & filters.command("cancel"))
async def cancel_process(c, m):
    if not is_admin(m):
        return
    if m.from_user.id in user_states:
        user_states.pop(m.from_user.id, None)
        await m.reply_text("🚫 सुरू असलेली प्रोसेस रद्द केली आहे.")
    else:
        await m.reply_text("ℹ️ सध्या कोणतीही प्रोसेस सुरू नाही.")

# --- 13. सेट झालेले शेड्यूल तपासणे व रद्द करणे ---
@app.on_message(filters.private & filters.command("schedules"))
async def list_schedules(c, m):
    if not is_admin(m):
        return

    jobs = [job async for job in schedules_col.find({"status": "pending"}).sort("run_at_ts", 1)]
    if not jobs:
        return await m.reply_text("📭 सध्या एकही पेंडिंग शेड्यूल सेट केलेले नाही.")

    lines = ["📅 **सध्या सेट असलेले शेड्यूल:**\n"]
    for i, job in enumerate(jobs, 1):
        custom = job.get("custom_channels")
        tag = f" (कस्टम: {len(custom)} चॅनेल्स)" if custom else ""
        lines.append(
            f"**{i}.** 🆔 `{job['schedule_id']}` | **{mode_label(job['mode'])}{tag}**\n"
            f"   ⏰ {job['display_time']} | 📦 {len(job['posts'])} पोस्ट्स"
        )
    lines.append("\nकोणतेही शेड्यूल रद्द करण्यासाठी: `/cancel_schedule ID`")
    await m.reply_text("\n".join(lines))

@app.on_message(filters.private & filters.command("cancel_schedule"))
async def cancel_saved_schedule(c, m):
    if not is_admin(m):
        return

    if len(m.command) < 2:
        return await m.reply_text("❌ फॉरमॅट: `/cancel_schedule ID`\n*(ID पाहण्यासाठी `/schedules` पाठवा)*")

    s_id = m.command[1].strip().upper()
    res = await schedules_col.delete_one({"schedule_id": s_id, "status": "pending"})
    if res.deleted_count:
        await m.reply_text(f"🗑️ शेड्यूल `{s_id}` यशस्वीरित्या रद्द केले आहे!")
    else:
        await m.reply_text(f"❌ `{s_id}` हे पेंडिंग शेड्यूल सापडले नाही.")

# --- 14. लगेच ब्रॉडकास्ट (Instant Broadcast) ---
@app.on_message(filters.private & filters.command(["broadcast_marathi", "broadcast_hindi"]))
async def b_cast(client, message):
    if not is_admin(message):
        return

    if not message.reply_to_message:
        return await message.reply_text("❌ पोस्टला रिप्लाय देऊन कमांड पाठवा!")

    mode = "marathi" if "marathi" in message.command[0].lower() else "hindi"
    col = get_col(mode)

    sent_ids = []
    sent_count = 0
    failed_count = 0
    failed_details = {}

    async for ch in col.find({}):
        ch_id = ch["chat_id"]
        ok, result = await api_copy_message(ch_id, message.chat.id, message.reply_to_message.id)
        if ok:
            sent_ids.append([ch_id, result])
            sent_count += 1
        else:
            failed_count += 1
            failed_details[ch_id] = result
            print(f"Broadcast Error ({ch_id}): {result}", flush=True)
        await asyncio.sleep(1.5)

    await msg_col.update_one({"type": mode}, {"$set": {"sent_ids": sent_ids}}, upsert=True)
    report = f"✅ पूर्ण झाले! {sent_count} चॅनेल्सवर मेसेज पाठवला.\n❌ अयशस्वी: {failed_count}"
    if failed_details:
        report += "\n\n⚠️ **फेल झालेले चॅनेल्स:**\n"
        for cid, reason in failed_details.items():
            label = await format_channel_label(cid)
            report += f"• {label} → {reason}\n"
    await message.reply_text(report)

# --- 15. चॅनेल अ‍ॅड, रिमूव्ह, डिलीट आणि स्टॅट्स ---
@app.on_message(filters.private & filters.command(["add_marathi", "add_hindi"]))
async def add_ch(c, m):
    if not is_admin(m):
        return
    mode = "marathi" if "marathi" in m.command[0].lower() else "hindi"
    col = get_col(mode)
    try:
        c_id = int(m.command[1].strip())
        await col.update_one({"chat_id": c_id}, {"$set": {"chat_id": c_id}}, upsert=True)
        label = await format_channel_label(c_id)
        await m.reply_text(f"✅ {label} ({mode_label(mode)}) सेव्ह झाला!")
    except Exception:
        await m.reply_text("❌ फॉरमॅट चुकीचा आहे! उदा: `/add_marathi -1001234567890`")

@app.on_message(filters.private & filters.command(["remove_marathi", "remove_hindi"]))
async def remove_ch(c, m):
    if not is_admin(m):
        return
    mode = "marathi" if "marathi" in m.command[0].lower() else "hindi"
    col = get_col(mode)
    try:
        c_id = int(m.command[1].strip())
        res = await col.delete_one({"chat_id": c_id})
        if res.deleted_count:
            await m.reply_text(f"🗑️ `{c_id}` ({mode_label(mode)}) काढून टाकला!")
        else:
            await m.reply_text("❌ हा चॅनेल डेटाबेसमध्ये सापडला नाही.")
    except Exception:
        await m.reply_text("❌ फॉरमॅट चुकीचा आहे! उदा: `/remove_marathi -1001234567890`")

@app.on_message(filters.private & filters.command(["delete_marathi", "delete_hindi"]))
async def del_cast(c, m):
    if not is_admin(m):
        return
    mode = "marathi" if "marathi" in m.command[0].lower() else "hindi"
    data = await msg_col.find_one({"type": mode})
    if not data or not data.get("sent_ids"):
        return await m.reply_text("ℹ️ डिलीट करण्यासाठी कोणतीही जुनी पोस्ट सापडली नाही.")

    deleted = 0
    for c_id, m_id in data["sent_ids"]:
        if await api_delete_message(c_id, m_id):
            deleted += 1
        await asyncio.sleep(0.3)
    await msg_col.delete_one({"type": mode})
    await m.reply_text(f"🗑️ शेवटच्या ब्रॉडकास्टमधील {deleted} मेसेजेस डिलीट केले!")

@app.on_message(filters.private & filters.command(["stats_marathi", "stats_hindi"]))
async def show_stats(c, m):
    if not is_admin(m):
        return
    mode = "marathi" if "marathi" in m.command[0].lower() else "hindi"
    col = get_col(mode)
    try:
        count = await col.count_documents({})
        pending = await schedules_col.count_documents({"mode": mode, "status": "pending"})
        await m.reply_text(
            f"📊 **{mode_label(mode)} माहिती:**\n"
            f"• नोंदणीकृत चॅनेल्स: **{count}**\n"
            f"• पेंडिंग शेड्यूल: **{pending}**\n\n"
            f"*(चॅनेल्सची नावे व ID पाहण्यासाठी `/check_{mode}` पाठवा)*"
        )
    except Exception as e:
        print(f"Stats Error: {e}", flush=True)
        await m.reply_text("❌ डेटाबेस एरर आला आहे!")

# --- 16. चॅनेल्स, वेळ आणि पोस्ट्स स्वीकारणारा हँडलर ---
@app.on_message(filters.private)
async def handle_schedule_flow(c, m):
    if not is_admin(m):
        return
    if m.text and m.text.startswith("/"):
        return

    user_id = m.from_user.id
    state = user_states.get(user_id)
    if not state:
        return

    # स्टेप १ (कस्टमसाठी): चॅनेल्स निवडणे
    if state["step"] == "waiting_channels":
        if not m.text:
            return await m.reply_text("❌ कृपया चॅनेलचे नंबर (उदा. `5, 6`) किंवा चॅनेल IDs टेक्स्टमध्ये पाठवा.")

        selected, invalid = parse_custom_channels(m.text, state.get("saved_channels", []))
        if not selected:
            return await m.reply_text(
                "❌ एकही वैध चॅनेल ओळखता आला नाही!\n"
                "कृपया यादीतील नंबर (उदा. `5, 6`) किंवा पूर्ण ID (उदा. `-1001234567890`) पाठवा."
            )

        state["custom_channels"] = selected
        state["step"] = "waiting_time"

        selected_lines = [f"• {await format_channel_label(cid)}" for cid in selected]
        warn = f"\n⚠️ चुकीचे/दुर्लक्षित: `{', '.join(invalid)}`" if invalid else ""
        now_str = datetime.now(IST).strftime("%I:%M %p IST")

        await m.reply_text(
            f"✅ **निवडलेले चॅनेल्स ({len(selected)}):**\n"
            + "\n".join(selected_lines)
            + f"{warn}\n\n"
            f"⏰ **आता वेळ सांगा:**\n"
            f"• लगेच पाठवण्यासाठी **`now`** लिहा\n"
            f"• शेड्यूलसाठी वेळ लिहा (उदा. `11 am`, `9:30 pm`)\n"
            f"🕒 सध्याची वेळ: `{now_str}`"
        )
        return

    # स्टेप २: वेळ किंवा 'now' स्वीकारणे
    if state["step"] == "waiting_time":
        if not m.text:
            return await m.reply_text("❌ कृपया वेळ टेक्स्टमध्ये लिहा. उदा: `10 am` किंवा `9:30 pm`")

        text_clean = m.text.strip().lower()
        if state.get("allow_instant") and text_clean in ("now", "lagech", "लगेच"):
            state["instant"] = True
            state["step"] = "waiting_posts"
            return await m.reply_text(
                f"⚡ **लगेच पाठवण्याचा मोड सेट झाला!**\n\n"
                f"आता तुमच्या **{mode_label(state['mode'])}** पोस्ट्स पाठवा (१ ते {MAX_POSTS}).\n"
                f"सगळ्या पोस्ट्स पाठवून झाल्यावर `/done` पाठवा — लगेच निवडलेल्या चॅनेल्सवर पोस्ट्स जातील."
            )

        target_dt = parse_ist_time(m.text)
        if not target_dt:
            extra_hint = " किंवा लगेच पाठवण्यासाठी `now`" if state.get("allow_instant") else ""
            return await m.reply_text(
                f"❌ ही वेळ समजली नाही!\n"
                f"कृपया अशी वेळ पाठवा: `10 am`, `10:30 am`, `9 pm` किंवा `21:30`{extra_hint}"
            )

        state["instant"] = False
        state["run_at_ts"] = target_dt.timestamp()
        state["display_time"] = target_dt.strftime("%d %b %Y, %I:%M %p IST")
        state["step"] = "waiting_posts"

        await m.reply_text(
            f"✅ वेळ सेट झाली: **{state['display_time']}**\n\n"
            f"आता तुमच्या **{mode_label(state['mode'])}** पोस्ट्स पाठवा (१ ते {MAX_POSTS}).\n"
            f"सगळ्या पोस्ट्स पाठवून झाल्यावर `/done` पाठवा."
        )
        return

    # स्टेप ३: पोस्ट्स जमा करणे (जास्तीत जास्त १०)
    if state["step"] == "waiting_posts":
        if len(state["posts"]) >= MAX_POSTS:
            return

        state["posts"].append({"chat_id": m.chat.id, "message_id": m.id})
        count = len(state["posts"])

        if count >= MAX_POSTS:
            saved_state = user_states.pop(user_id, None)
            if saved_state:
                await process_completed_state(m, saved_state)
        else:
            action_txt = "पाठवण्यासाठी" if state.get("instant") else "शेड्यूल पक्के करण्यासाठी"
            await m.reply_text(
                f"✅ पोस्ट **{count}/{MAX_POSTS}** जोडली गेली!\n"
                f"अजून पोस्ट पाठवा किंवा {action_txt} `/done` पाठवा."
            )

# --- 17. मुख्य एक्झिक्युशन ---
async def main():
    await app.start()
    asyncio.create_task(scheduler_loop())
    print("Bot and Scheduler are Running...", flush=True)
    await idle()
    await app.stop()

if __name__ == "__main__":
    flask_thread = threading.Thread(target=run_flask, daemon=True)
    flask_thread.start()
    app.run(main())
