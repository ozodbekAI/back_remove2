import asyncio
import uuid
from aiogram import Router, F
from aiogram.types import Message, FSInputFile, InputMediaPhoto
from aiogram.fsm.context import FSMContext
from services.image_service import ImageService
from keyboards.inline_keyboards import get_result_keyboard
from utils.file_utils import download_temp_file, save_temp_bytes, cleanup_file, cleanup_temp_dir
from photos.processor import validate_image_bytes, is_valid_image_file
from config import settings
from utils.logger import logger
from database.connection import get_async_session
from repositories.image_repositories import ImageRepository
from repositories.user_repository import UserRepository

router = Router()

async def process_image_with_retry(original_bytes, retries=2, improved=False):
    """Rasmni qayta ishlash - standard yoki improved"""
    last_exception = None
    for attempt in range(1, retries + 1):
        try:
            # Background removal
            transparent_bytes = ImageService.remove_background(original_bytes, improved=improved)
            
            # Qora-oq versiya
            bw_bytes = ImageService.convert_to_black_and_white(transparent_bytes)
            
            return transparent_bytes, bw_bytes
        except Exception as e:
            last_exception = e
            await asyncio.sleep(1)
    raise last_exception


async def check_spam_limit(user_id: int) -> tuple[bool, bool]:
    """Spam limit tekshirish"""
    async for session in get_async_session():
        image_repo = ImageRepository(session)
        user_repo = UserRepository(session)
        
        has_payment = await user_repo.has_paid(user_id)
        if has_payment:
            return False, True
        
        unpaid_count = await image_repo.count_unpaid_last_24h(user_id)
        if unpaid_count >= 20:
            return True, False
        
        return False, False


async def process_and_send_images(
    message: Message, 
    state: FSMContext, 
    original_bytes: bytes, 
    user_id: int
):
    """Rasmlarni qayta ishlash - FAQAT standard versiya watermark bilan"""
    
    is_limited, has_payment = await check_spam_limit(user_id)
    
    if is_limited:
        await message.answer(
            "⚠️ Вы достигли лимита обработок.\n"
            "Пожалуйста, попробуйте завтра или оплатите любую фотографию для безлимитной обработки."
        )
        return
    
    # Standard versiya
    transparent_bytes, bw_bytes = await process_image_with_retry(original_bytes, retries=2, improved=False)
    
    image_key = str(uuid.uuid4())
    logger.info(f"User {user_id}: Generated key {image_key}")

    # Watermark qo'shish
    transparent_watermarked = ImageService.add_watermarks(transparent_bytes)
    bw_watermarked = ImageService.add_watermarks(bw_bytes)
    
    # Bazaga saqlash
    async for session in get_async_session():
        image_repo = ImageRepository(session)
        user_repo = UserRepository(session)
        
        user = await user_repo.get_or_create(user_id)
        await image_repo.create(
            user.id, 
            image_key, 
            original_image=original_bytes,
            watermarked_image_bg=transparent_watermarked,
            watermarked_image_wb=bw_watermarked
        )

    temp_transparent = await save_temp_bytes(transparent_watermarked, f"trans_w_{user_id}_{image_key}.png")
    temp_bw = await save_temp_bytes(bw_watermarked, f"bw_w_{user_id}_{image_key}.png")
    
    # Keyboard - 490₽ uchun
    markup = get_result_keyboard(user_id, image_key, settings.price)
    
    caption = (
        f"✅ Готово — 2 версии с водяными знаками:\n"
        f"1️⃣ Прозрачный фон\n"
        f"2️⃣ Черно-белая\n\n"
        f"💰 Полные версии без водяных знаков — {settings.price}₽\n"
        f"Нажмите кнопку ниже, чтобы оплатить."
    )
    
    # Media guruhini yuborish
    messages = await message.answer_media_group(
        media=[
            InputMediaPhoto(
                media=FSInputFile(temp_transparent),
                caption="1️⃣ Прозрачный фон (с водяными знаками) 2️⃣ Черно-белая (с водяными знаками)"
            ),
            InputMediaPhoto(
                media=FSInputFile(temp_bw),
                caption=None
            )
        ],
        reply_to_message_id=message.message_id
    )
    
    # Caption va buttonlar
    result_msg = await message.answer(
        caption,
        reply_to_message_id=messages[-1].message_id,
        reply_markup=markup,
        parse_mode="Markdown"
    )
    
    result_msg_id = result_msg.message_id
    
    cleanup_file(temp_transparent)
    cleanup_file(temp_bw)
    
    # ✅ MUHIM: Message ID'larni bazaga saqlash (media group + text message)
    message_ids = [msg.message_id for msg in messages]
    message_ids.append(result_msg_id)
    
    async for session in get_async_session():
        image_repo = ImageRepository(session)
        await image_repo.save_message_ids(image_key, message_ids)
        logger.info(f"Saved initial message IDs {message_ids} for {image_key}")
    
    # State'ga saqlash
    data = await state.get_data()
    images = data.get('images', {})
    images[image_key] = {
        'transparent': transparent_bytes,
        'bw': bw_bytes,
        'paid': False,
        'result_msg_id': result_msg_id,
        'price': settings.price,
        'version': 'standard'
    }
    await state.update_data(images=images)


@router.message(F.photo)
async def photo_handler(message: Message, state: FSMContext):
    """Rasm yuklash"""
    user_id = message.from_user.id

    if message.caption:
        return

    temp_path = temp_dir = None
    try:
        await message.answer("⏳ Обрабатываю изображение... Это может занять до 1 минуты.")

        photo = message.photo[-1]
        file = await message.bot.get_file(photo.file_id)
        temp_path, temp_dir = await download_temp_file(message.bot, file.file_path, user_id)

        with open(temp_path, "rb") as f:
            original_bytes = f.read()

        if not validate_image_bytes(original_bytes):
            await message.answer("❌ Неверный формат фото.")
            return

        await process_and_send_images(message, state, original_bytes, user_id)

    except Exception as e:
        logger.exception(f"Error in photo_handler: {e}")
        await message.answer("❌ Ошибка при обработке фото.")
    finally:
        cleanup_file(temp_path)
        if temp_dir:
            cleanup_temp_dir(temp_dir)


@router.message(F.document)
async def document_handler(message: Message, state: FSMContext):
    """Fayl yuklash"""
    user_id = message.from_user.id

    if message.caption:
        return

    temp_path = temp_dir = None
    try:
        await message.answer("⏳ Обрабатываю файл...")

        document = message.document
        if not is_valid_image_file(document.file_name, document.mime_type):
            await message.answer("❌ Файл не является изображением.")
            return

        file = await message.bot.get_file(document.file_id)
        temp_path, temp_dir = await download_temp_file(message.bot, file.file_path, user_id)

        with open(temp_path, "rb") as f:
            original_bytes = f.read()

        if not validate_image_bytes(original_bytes):
            await message.answer("❌ Неверный формат файла.")
            return

        await process_and_send_images(message, state, original_bytes, user_id)

    except Exception as e:
        logger.exception(f"Error in document_handler: {e}")
        await message.answer("❌ Ошибка при обработке файла.")
    finally:
        cleanup_file(temp_path)
        if temp_dir:
            cleanup_temp_dir(temp_dir)