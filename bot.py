"""
Telegram Camera Bot
===================
Bot jo user ki photo receive karta hai, unique link generate karta hai,
aur link ke through camera se photos capture karke wapas bhejta hai.

Flow:
1. User A sends photo to bot
2. Bot generates unique link
3. User B opens link → auto camera permission → 20 photos captured
4. Photos sent to User A via bot
"""

import os
import uuid
import asyncio
from datetime import datetime
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import (
    Application,
    CommandHandler,
    MessageHandler,
    filters,
    ContextTypes,
    CallbackQueryHandler,
)
from flask import Flask, render_template, request, jsonify
import requests

# ============ CONFIGURATION ============
BOT_TOKEN = os.environ.get("BOT_TOKEN", "YOUR_BOT_TOKEN_HERE")
WEBHOOK_URL = os.environ.get("WEBHOOK_URL", "https://your-app.onrender.com")
DATABASE = {}  # Simple in-memory database

# ============ FLASK APP ============
flask_app = Flask(__name__)

@flask_app.route("/")
def home():
    return "🤖 Telegram Camera Bot is running!"

@flask_app.route("/cam/<unique_id>")
def camera_page(unique_id):
    """Camera capture page render karta hai"""
    if unique_id not in DATABASE:
        return "❌ Invalid or expired link", 404
    
    data = DATABASE[unique_id]
    data["status"] = "camera_opened"
    
    return render_template("camera.html", unique_id=unique_id, photo=data.get("photo"))

@flask_app.route("/upload", methods=["POST"])
def upload_photos():
    """Photos receive karta hai aur Telegram pe bhejta hai"""
    try:
        data = request.json
        unique_id = data.get("unique_id")
        photos = data.get("photos", [])
        
        if unique_id not in DATABASE:
            return jsonify({"error": "Invalid ID"}), 400
        
        if len(photos) == 0:
            return jsonify({"error": "No photos received"}), 400
        
        # Store photos in database
        DATABASE[unique_id]["photos"] = photos
        DATABASE[unique_id]["status"] = "photos_received"
        DATABASE[unique_id]["received_at"] = datetime.now().isoformat()
        
        # Send photos to original user via bot
        asyncio.run(send_photos_to_user(unique_id))
        
        return jsonify({"success": True, "count": len(photos)})
    
    except Exception as e:
        return jsonify({"error": str(e)}), 500

async def send_photos_to_user(unique_id):
    """Photos ko original user ko Telegram pe bhejta hai"""
    data = DATABASE.get(unique_id)
    if not data:
        return
    
    user_id = data["user_id"]
    photos = data.get("photos", [])
    
    if not photos:
        return
    
    # Create bot instance
    bot = Application.builder().token(BOT_TOKEN).build()
    
    # Send message
    await bot.bot.send_message(
        chat_id=user_id,
        text=f"📸 *{len(photos)} photos captured!*\n\nOriginal photo aapne bheji thi. Ab captured photos dekhiye:",
        parse_mode="Markdown"
    )
    
    # Send photos as media group (max 10 per group)
    media_group = []
    for i, photo in enumerate(photos):
        media_group.append({
            "type": "photo",
            "media": photo,
            "caption": f"Photo {i+1}/{len(photos)}" if i == 0 else None
        })
        
        # Send in batches of 10
        if len(media_group) == 10 or i == len(photos) - 1:
            try:
                await bot.bot.send_media_group(
                    chat_id=user_id,
                    media=media_group
                )
            except Exception as e:
                print(f"Error sending media group: {e}")
            media_group = []
    
    # Cleanup
    DATABASE[unique_id]["status"] = "completed"

# ============ TELEGRAM BOT HANDLERS ============

async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Start command handler"""
    await update.message.reply_text(
        "🤖 *Welcome to Camera Capture Bot!*\n\n"
        "1️⃣ Send me a photo\n"
        "2️⃣ I'll generate a unique link\n"
        "3️⃣ Share that link with anyone\n"
        "4️⃣ They open it → camera permission → photos captured → you get them!\n\n"
        "⚠️ *Note:* Link expires in 10 minutes.",
        parse_mode="Markdown"
    )

async def photo_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Photo receive handler"""
    user = update.effective_user
    user_id = user.id
    
    # Generate unique ID
    unique_id = str(uuid.uuid4())[:8]
    
    # Get the photo file
    photo = update.message.photo[-1]
    file = await context.bot.get_file(photo.file_id)
    
    # Store in database
    DATABASE[unique_id] = {
        "user_id": user_id,
        "user_name": user.full_name,
        "created_at": datetime.now().isoformat(),
        "status": "link_generated",
        "photos": [],
        "photo": file.file_path
    }
    
    # Create link
    link = f"{WEBHOOK_URL}/cam/{unique_id}"
    
    # Create inline keyboard
    keyboard = [
        [InlineKeyboardButton("🔗 Copy Link", url=link)],
        [InlineKeyboardButton("📤 Share Link", switch_inline_query=link)]
    ]
    reply_markup = InlineKeyboardMarkup(keyboard)
    
    # Send link
    await update.message.reply_text(
        f"✅ *Photo received!*\n\n"
        f"🔗 *Your unique link:*\n`{link}`\n\n"
        f"⏰ *Expires in:* 10 minutes\n"
        f"📸 *Flow:* Link kholega → Camera permission → 20 photos → Aapko mil jaayengi\n\n"
        f"*Share this link with anyone:*",
        parse_mode="Markdown",
        reply_markup=reply_markup
    )

async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Help command handler"""
    await update.message.reply_text(
        "📖 *How to use:*\n\n"
        "1️⃣ Send any photo to me\n"
        "2️⃣ I'll give you a unique link\n"
        "3️⃣ Send that link to anyone\n"
        "4️⃣ They open it → allow camera → 20 photos captured\n"
        "5️⃣ Photos automatically come back to you!\n\n"
        "⚠️ *Important:*\n"
        "• Link expires in 10 minutes\n"
        "• Camera permission is required\n"
        "• Photos are sent directly via Telegram\n\n"
        "Type /start to begin!",
        parse_mode="Markdown"
    )

async def error_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Error handler"""
    print(f"Error: {context.error}")

# ============ MAIN ============

def run_bot():
    """Telegram bot run karta hai"""
    application = Application.builder().token(BOT_TOKEN).build()
    
    # Add handlers
    application.add_handler(CommandHandler("start", start_command))
    application.add_handler(CommandHandler("help", help_command))
    application.add_handler(MessageHandler(filters.PHOTO, photo_handler))
    application.add_error_handler(error_handler)
    
    # Run bot
    print("🤖 Bot is running...")
    application.run_polling(allowed_updates=Update.ALL_TYPES)

def run_flask():
    """Flask web server run karta hai"""
    print("🌐 Web server starting on port 5000...")
    flask_app.run(host="0.0.0.0", port=5000, debug=False)

if __name__ == "__main__":
    import threading
    
    # Run Flask in separate thread
    flask_thread = threading.Thread(target=run_flask, daemon=True)
    flask_thread.start()
    
    # Run bot in main thread
    run_bot()
