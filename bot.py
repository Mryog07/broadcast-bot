import os
import re
import uuid
import asyncio
import threading
from datetime import datetime, timedelta, timezone
from flask import Flask
from pyrogram import Client, filters, idle
from pyrogram.errors import FloodWait
from motor.motor_asyncio import AsyncIOMotorClient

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
raw_admins = os.environ.get("ADMIN_ID", "")
ADMIN_IDS = [int(x.strip()) for x in raw_admins.split(",") if x.strip().isdigit()]
MAX_POSTS = 10

app = Client(
    "mtc_unified_bot",
    api_id=int(os.environ.get("API_ID", 30767171)),
    api_hash=os.environ.get("API_HASH", "af363a055e5c68096847d64871c758c5"),
    bot_token=os.environ.get("API_TOKEN")
)

# --- 3. MongoDB कनेक्शन ---
mongo_uri = os.environ.get("MONGO_URI")
mongo_client = AsyncIOMotorClient(mongo_uri)
db = mongo_client.mtc_unified_db
marathi_col = db.marathi_channels
hindi_col = db.hindi_channels
msg_col = db.messages
schedules_col = db.schedules

# शेड्यूल स्टेप्स लक्षात ठेवण्यासाठी तात्पुरती मेमरी
user_states = {}

def is_admin(message):
    return bool(message.from_user and message.from_user.id in ADMIN_IDS)

def get_col(mode):
    return marathi_col if mode == "marathi" else hindi_col

def mode_label(mode):
    return "मराठी" if mode == "marathi" else "हिंदी"

# --- 4. IST वेळ ओळखणारे फंक्शन (उदा. 10 am, 9:30 pm, 14:00) ---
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

# --- 5. शेड्यूल डेटाबेसमध्ये सेव्ह करून कन्फर्मेशन देणारे फंक्शन ---
async def finalize_schedule(message, state):
    mode = state["mode"]
    posts = state["posts"]
    col = get_col(mode)
    ch_count = await col.count_documents({})
    schedule_id = uuid.uuid4().hex[:6].upper()

    doc = {
        "schedule_id": schedule_id,
        "mode": mode,
        "run_at_ts": state["run_at_ts"],
        "display_time": state["display_time"],
        "posts": posts,
        "created_by": message.from_user.id,
        "status": "pending",
        "created_at": datetime.now(IST).strftime("%d %b %Y, %I:%M %p IST")
    }

    try:
        await schedules_col.insert_one(doc)
        await message.reply_text(
            f"✅ **शेड्यूल यशस्वीरित्या सेट झाले आहे!**\n\n"
            f"🆔 शेड्यूल ID: `{schedule_id}`\n"
            f"📂 प्रकार: {mode_label(mode)}\n"
            f"⏰ वेळ: **{state['display_time']}**\n"
            f"📦 एकूण पोस्ट्स: {len(posts)}\n"
            f"📢 एकूण चॅनेल्स: {ch_count}\n\n"
            f"ठरलेल्या वेळेला या सर्व पोस्ट्स आपोआप चॅनेल्सवर पाठवल्या जातील.\n"
            f"*(टीप: शेड्यूल पूर्ण होईपर्यंत या चॅटमधून या पोस्ट्स डिलीट करू नका.)*"
        )
    except Exception as e:
        print(f"Schedule Save Error: {e}")
        await message.reply_text("❌ शेड्यूल डेटाबेसमध्ये सेव्ह झाले नाही! कृपया पुन्हा प्रयत्न करा.")

# --- 6. शेड्यूल केलेली पोस्ट ठरलेल्या वेळेला पाठवणारे फंक्शन ---
async def execute_scheduled_job(job):
    mode = job["mode"]
    posts = job["posts"]
    schedule_id = job["schedule_id"]
    notify_id = job.get("created_by") or (ADMIN_IDS[0] if ADMIN_IDS else None)
    col = get_col(mode)

    channels = [ch["chat_id"] async for ch in col.find({})]
    sent_ids = []
    sent_count = 0
    failed_count = 0

    if notify_id:
        try:
            await app.send_message(
                notify_id,
                f"🚀 **शेड्यूल ब्रॉडकास्ट सुरू झाले आहे!**\n"
                f"🆔 ID: `{schedule_id}` | 📂 {mode_label(mode)}\n"
                f"📦 पोस्ट्स: {len(posts)} | 📢 चॅनेल्स: {len(channels)}"
            )
        except Exception:
            pass

    for post in posts:
        for ch_id in channels:
            try:
                sent = await app.copy_message(
                    chat_id=ch_id,
                    from_chat_id=post["chat_id"],
                    message_id=post["message_id"]
                )
                sent_ids.append([ch_id, sent.id])
                sent_count += 1
                await asyncio.sleep(2)
            except FloodWait as fw:
                await asyncio.sleep(fw.value + 1)
                try:
                    sent = await app.copy_message(
                        chat_id=ch_id,
                        from_chat_id=post["chat_id"],
                        message_id=post["message_id"]
                    )
                    sent_ids.append([ch_id, sent.id])
                    sent_count += 1
                except Exception as e:
                    print(f"Retry Error ({ch_id}): {e}")
                    failed_count += 1
            except Exception as e:
                print(f"Schedule Broadcast Error ({ch_id}): {e}")
                failed_count += 1

    if sent_ids:
        await msg_col.update_one({"type": mode}, {"$set": {"sent_ids": sent_ids}}, upsert=True)

    await schedules_col.delete_one({"_id": job["_id"]})

    if notify_id:
        try:
            await app.send_message(
                notify_id,
                f"✅ **शेड्यूल ब्रॉडकास्ट पूर्ण झाले!**\n\n"
                f"🆔 ID: `{schedule_id}`\n"
                f"📂 प्रकार: {mode_label(mode)}\n"
                f"📦 पाठवलेल्या पोस्ट्स: {len(posts)}\n"
                f"📤 यशस्वी मेसेजेस: {sent_count}\n"
                f"❌ अयशस्वी: {failed_count}"
            )
        except Exception as e:
            print(f"Admin Notify Error: {e}")

# --- 7. बॅकग्राउंड शेड्युलर लूप (दर 15 सेकंदांनी तपासणी) ---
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
            print(f"Scheduler Loop Error: {e}")
        await asyncio.sleep(15)

# --- 8. स्टार्ट आणि ID कमांड्स ---
@app.on_message(filters.private & filters.command("id"))
async def show_id(c, m):
    await m.reply_text(f"🆔 तुमचा Telegram User ID:\n`{m.from_user.id}`")

@app.on_message(filters.private & filters.command("start"))
async def start(c, m):
    now_str = datetime.now(IST).strftime("%I:%M %p IST")
    await m.reply_text(
        f"🚀 **MTC Unified Bot सक्रिय आहे!**\n"
        f"🕒 सध्याची वेळ: `{now_str}`\n\n"
        f"**📅 शेड्यूल कमांड्स:**\n"
        f"• `/schedule_marathi` - मराठी पोस्ट्स शेड्यूल करा\n"
        f"• `/schedule_hindi` - हिंदी पोस्ट्स शेड्यूल करा\n"
        f"• `/schedules` - सेट केलेले सर्व शेड्यूल पहा\n"
        f"• `/cancel_schedule ID` - शेड्यूल रद्द करा\n\n"
        f"**📢 लगेच ब्रॉडकास्ट व इतर कमांड्स:**\n"
        f"• `/broadcast_marathi` / `/broadcast_hindi`\n"
        f"• `/delete_marathi` / `/delete_hindi`\n"
        f"• `/add_marathi ID` / `/add_hindi ID`\n"
        f"• `/remove_marathi ID` / `/remove_hindi ID`\n"
        f"• `/stats_marathi` / `/stats_hindi`\n"
        f"• `/id` - तुमचा User ID पहा"
    )

# --- 9. शेड्यूल सुरू करण्याच्या कमांड्स ---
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
        return await m.reply_text("ℹ️ सध्या कोणतीही शेड्यूल प्रोसेस सुरू नाही.")

    if not state["posts"]:
        return await m.reply_text("❌ तुम्ही अजून एकही पोस्ट पाठवलेली नाही! किमान १ पोस्ट पाठवा किंवा `/cancel` करा.")

    saved_state = user_states.pop(user_id, None)
    if saved_state:
        await finalize_schedule(m, saved_state)

@app.on_message(filters.private & filters.command("cancel"))
async def cancel_process(c, m):
    if not is_admin(m):
        return
    if m.from_user.id in user_states:
        user_states.pop(m.from_user.id, None)
        await m.reply_text("🚫 सुरू असलेली शेड्यूल प्रोसेस रद्द केली आहे.")
    else:
        await m.reply_text("ℹ️ सध्या कोणतीही प्रोसेस सुरू नाही.")

# --- 10. सेट झालेले शेड्यूल तपासणे व रद्द करणे ---
@app.on_message(filters.private & filters.command("schedules"))
async def list_schedules(c, m):
    if not is_admin(m):
        return

    jobs = [job async for job in schedules_col.find({"status": "pending"}).sort("run_at_ts", 1)]
    if not jobs:
        return await m.reply_text("📭 सध्या एकही पेंडिंग शेड्यूल सेट केलेले नाही.")

    lines = ["📅 **सध्या सेट असलेले शेड्यूल:**\n"]
    for i, job in enumerate(jobs, 1):
        lines.append(
            f"**{i}.** 🆔 `{job['schedule_id']}` | **{mode_label(job['mode'])}**\n"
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

# --- 11. लगेच ब्रॉडकास्ट (Instant Broadcast) ---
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

    async for ch in col.find({}):
        try:
            sent = await message.reply_to_message.copy(ch["chat_id"])
            sent_ids.append([ch["chat_id"], sent.id])
            sent_count += 1
            await asyncio.sleep(2)
        except FloodWait as fw:
            await asyncio.sleep(fw.value + 1)
            try:
                sent = await message.reply_to_message.copy(ch["chat_id"])
                sent_ids.append([ch["chat_id"], sent.id])
                sent_count += 1
            except Exception as e:
                print(f"Retry Error: {e}")
                failed_count += 1
        except Exception as e:
            print(f"Error: {e}")
            failed_count += 1

    await msg_col.update_one({"type": mode}, {"$set": {"sent_ids": sent_ids}}, upsert=True)
    await message.reply_text(
        f"✅ पूर्ण झाले! {sent_count} चॅनेल्सवर मेसेज पाठवला.\n❌ अयशस्वी: {failed_count}"
    )

# --- 12. चॅनेल अ‍ॅड, रिमूव्ह, डिलीट आणि स्टॅट्स ---
@app.on_message(filters.private & filters.command(["add_marathi", "add_hindi"]))
async def add_ch(c, m):
    if not is_admin(m):
        return
    mode = "marathi" if "marathi" in m.command[0].lower() else "hindi"
    col = get_col(mode)
    try:
        c_id = int(m.command[1].strip())
        await col.update_one({"chat_id": c_id}, {"$set": {"chat_id": c_id}}, upsert=True)
        await m.reply_text(f"✅ `{c_id}` ({mode_label(mode)}) सेव्ह झाला!")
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
        try:
            await c.delete_messages(c_id, m_id)
            deleted += 1
        except Exception:
            pass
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
            f"• पेंडिंग शेड्यूल: **{pending}**"
        )
    except Exception as e:
        print(f"Stats Error: {e}")
        await m.reply_text("❌ डेटाबेस एरर आला आहे!")

# --- 13. वेळ आणि पोस्ट्स स्वीकारणारा हँडलर (शेवटी ठेवणे आवश्यक) ---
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

    # स्टेप १: वेळ स्वीकारणे
    if state["step"] == "waiting_time":
        if not m.text:
            return await m.reply_text("❌ कृपया वेळ टेक्स्टमध्ये लिहा. उदा: `10 am` किंवा `9:30 pm`")

        target_dt = parse_ist_time(m.text)
        if not target_dt:
            return await m.reply_text(
                "❌ ही वेळ समजली नाही!\n"
                "कृपया अशी वेळ पाठवा: `10 am`, `10:30 am`, `9 pm` किंवा `21:30`"
            )

        state["run_at_ts"] = target_dt.timestamp()
        state["display_time"] = target_dt.strftime("%d %b %Y, %I:%M %p IST")
        state["step"] = "waiting_posts"

        await m.reply_text(
            f"✅ वेळ सेट झाली: **{state['display_time']}**\n\n"
            f"आता तुमच्या **{mode_label(state['mode'])}** पोस्ट्स पाठवा (१ ते {MAX_POSTS}).\n"
            f"सगळ्या पोस्ट्स पाठवून झाल्यावर `/done` पाठवा."
        )
        return

    # स्टेप २: पोस्ट्स जमा करणे (जास्तीत जास्त १०)
    if state["step"] == "waiting_posts":
        if len(state["posts"]) >= MAX_POSTS:
            return

        state["posts"].append({"chat_id": m.chat.id, "message_id": m.id})
        count = len(state["posts"])

        if count >= MAX_POSTS:
            saved_state = user_states.pop(user_id, None)
            if saved_state:
                await finalize_schedule(m, saved_state)
        else:
            await m.reply_text(
                f"✅ पोस्ट **{count}/{MAX_POSTS}** जोडली गेली!\n"
                f"अजून पोस्ट पाठवा किंवा शेड्यूल पक्के करण्यासाठी `/done` पाठवा."
            )

# --- 14. मुख्य एक्झिक्युशन ---
async def main():
    await app.start()
    asyncio.create_task(scheduler_loop())
    print("Bot and Scheduler are Running...")
    await idle()
    await app.stop()

if __name__ == "__main__":
    flask_thread = threading.Thread(target=run_flask, daemon=True)
    flask_thread.start()
    app.run(main())
