from celery import Celery
from config import settings
from aiogram import Bot
from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton, BufferedInputFile, InputMediaPhoto
from utils.logger import logger
import asyncio
from sqlalchemy.ext.asyncio import create_async_engine, AsyncSession, async_sessionmaker
from sqlalchemy.pool import NullPool
from repositories.image_repositories import ImageRepository
from services.image_service import ImageService
from datetime import datetime, timedelta, timezone

celery_app = Celery(
    'photo_bot',
    broker=settings.redis_url,
    backend=settings.redis_url
)

celery_app.conf.update(
    task_serializer='json',
    accept_content=['json'],
    result_serializer='json',
    timezone='UTC',
    enable_utc=True,
    worker_prefetch_multiplier=1,
    worker_max_tasks_per_child=1000,
    beat_schedule={
        'send-improved-versions': {
            'task': 'tasks.discount_tasks.send_improved_versions',
            'schedule': 30,
        },
    },
)


async def delete_previous_messages(bot, telegram_id: int, message_ids: list):
    """Oldingi messagelarni o'chirish"""
    if not message_ids:
        return
    
    for msg_id in message_ids:
        try:
            await bot.delete_message(telegram_id, msg_id)
            logger.info(f"Deleted message {msg_id} for user {telegram_id}")
        except Exception as e:
            logger.warning(f"Could not delete message {msg_id}: {e}")
        await asyncio.sleep(0.1)


async def process_improved_version(original_bytes: bytes):
    """Yaxshilangan versiyani yaratish"""
    try:
        transparent_improved = ImageService.remove_background(original_bytes, improved=True)
        
        if not transparent_improved or len(transparent_improved) == 0:
            raise ValueError("Improved background removal returned empty data")
        
        bw_improved = ImageService.convert_to_black_and_white(transparent_improved)
        
        if not bw_improved or len(bw_improved) == 0:
            raise ValueError("B&W conversion returned empty data")
        
        logger.info(f"Improved versions created: transparent={len(transparent_improved)} bytes, bw={len(bw_improved)} bytes")
        return transparent_improved, bw_improved
    except Exception as e:
        logger.error(f"Failed to create improved version: {e}")
        raise


async def send_improved_offer(bot, telegram_id: int, image_key: str, 
                              watermarked_bg: bytes, watermarked_wb: bytes,
                              stage: str, watermarked_improved: bytes = None, watermarked_bw: bytes = None):
    """Yaxshilangan versiyani taklif qilish"""
    try:
        if not watermarked_bg or len(watermarked_bg) == 0:
            raise ValueError(f"watermarked_bg is empty for stage {stage}")
        if not watermarked_wb or len(watermarked_wb) == 0:
            raise ValueError(f"watermarked_wb is empty for stage {stage}")
        
        logger.info(f"Sending {stage}: bg={len(watermarked_bg)} bytes, wb={len(watermarked_wb)} bytes")
        
        keyboard = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(
                text=f"💳 Купить за {settings.price}₽",
                callback_data=f"pay_{telegram_id}_{image_key}"
            )],
            [InlineKeyboardButton(text="Не нравится результат", callback_data="not_like")]
        ])
        
        if stage == "improved":
            message_text = (
                f"✨ УЛУЧШЕННАЯ ВЕРСИЯ вашей фотографии!\n\n"
                f"🎯 Более качественная обработка:\n"
                f"• Лучше вырезаны детали\n"
                f"• Четче края\n"
                f"• Профессиональное качество\n\n"
                f"💰 Цена: {settings.price}₽\n"
                f"Получите версию БЕЗ водяных знаков!"
            )
        elif stage == "all_versions":
            message_text = (
                f"🎁 ВСЕ ВЕРСИИ вашей фотографии!\n\n"
                f"📦 Вы получите 4 фотографии:\n"
                f"1️⃣ Стандартная (прозрачный фон)\n"
                f"2️⃣ Стандартная (черно-белая)\n"
                f"3️⃣ Улучшенная (прозрачный фон)\n"
                f"4️⃣ Улучшенная (черно-белая)\n\n"
                f"💰 Цена: {settings.price}₽"
            )

        if stage != "improved" and watermarked_improved and watermarked_bw:
            # FIX 4: Improved rasmlarni ham validatsiya qilish
            if len(watermarked_improved) == 0 or len(watermarked_bw) == 0:
                raise ValueError("Improved watermarked images are empty")
            
            logger.info(f"Including improved: improved_bg={len(watermarked_improved)} bytes, improved_bw={len(watermarked_bw)} bytes")
            
            photo_bg = BufferedInputFile(watermarked_bg, filename=f"{stage}_{image_key}_bg.png")
            photo_wb = BufferedInputFile(watermarked_wb, filename=f"{stage}_{image_key}_wb.png")
            photo_improved_bg = BufferedInputFile(watermarked_improved, filename=f"{stage}_{image_key}_improved_bg.png")
            photo_improved_wb = BufferedInputFile(watermarked_bw, filename=f"{stage}_{image_key}_improved_wb.png")

            messages = await bot.send_media_group(
                telegram_id,
                media=[
                    InputMediaPhoto(media=photo_bg, caption="1️⃣ Стандартная (с водяными знаками)", parse_mode="Markdown"),
                    InputMediaPhoto(media=photo_wb, caption=None),
                    InputMediaPhoto(media=photo_improved_bg, caption="3️⃣ Улучшенная (с водяными знаками)", parse_mode="Markdown"),
                    InputMediaPhoto(media=photo_improved_wb, caption=None)
                ]
            )
        else:
            photo_bg = BufferedInputFile(watermarked_bg, filename=f"{stage}_{image_key}_bg.png")
            photo_wb = BufferedInputFile(watermarked_wb, filename=f"{stage}_{image_key}_wb.png")

            messages = await bot.send_media_group(
                telegram_id,
                media=[
                    InputMediaPhoto(
                        media=photo_bg, 
                        caption="1️⃣ Прозрачный фон (улучшенная, с водяными знаками) 2️⃣ Черно-белая (улучшенная, с водяными знаками)" if stage == "improved" else "Все версии (с водяными знаками)",
                        parse_mode="Markdown"
                    ),
                    InputMediaPhoto(media=photo_wb, caption=None)
                ]
            )
        
        msg = await bot.send_message(
            telegram_id,
            message_text,
            reply_to_message_id=messages[-1].message_id,
            reply_markup=keyboard,
            parse_mode="Markdown"
        )

        logger.info(f"✅ {stage} version sent successfully to user {telegram_id} for image {image_key}")
        
        message_ids = [msg.message_id for msg in messages]
        message_ids.append(msg.message_id)
        return message_ids
        
    except Exception as e:
        logger.error(f"Failed to send {stage} version to {telegram_id}: {e}", exc_info=True)
        return []


async def send_discount_offer(bot, telegram_id: int, image_key: str, price: int,
                              watermarked_bg: bytes, watermarked_wb: bytes, 
                              watermarked_improved: bytes = None, watermarked_bw: bytes = None):
    try:
        if not watermarked_bg or len(watermarked_bg) == 0:
            raise ValueError("watermarked_bg is empty for discount")
        if not watermarked_wb or len(watermarked_wb) == 0:
            raise ValueError("watermarked_wb is empty for discount")
        
        logger.info(f"Sending discount {price}₽: bg={len(watermarked_bg)} bytes, wb={len(watermarked_wb)} bytes")
        
        keyboard = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(
                text=f"💳 Купить за {price}₽ (скидка!)",
                callback_data=f"discount_pay_{telegram_id}_{image_key}_{price}"
            )],
            [InlineKeyboardButton(text="Не нравится результат", callback_data="not_like")]
        ])
        
        original_price = settings.price
        discount_percent = int(((original_price - price) / original_price) * 100)
        
        message_text = (
            f"🔥 СПЕЦИАЛЬНАЯ ЦЕНА!\n\n"
            f"💰 Скидка {discount_percent}%!\n"
            f"~~{original_price}₽~~ → **{price}₽**\n\n"
            f"📦 Вы получите ВСЕ 4 версии:\n"
            f"• Стандартная + Улучшенная\n"
            f"• Прозрачный фон + Черно-белая\n\n"
            f"⏰ Предложение ограничено!"
        )
        
        if watermarked_improved and watermarked_bw:
            if len(watermarked_improved) == 0 or len(watermarked_bw) == 0:
                logger.warning("Improved images are empty, sending only standard versions")
                watermarked_improved = None
                watermarked_bw = None
            else:
                logger.info(f"Including improved: improved_bg={len(watermarked_improved)} bytes, improved_bw={len(watermarked_bw)} bytes")
        
        if watermarked_improved and watermarked_bw:
            photo_bg = BufferedInputFile(watermarked_bg, filename=f"discount_{image_key}_bg.png")
            photo_wb = BufferedInputFile(watermarked_wb, filename=f"discount_{image_key}_wb.png")
            photo_improved_bg = BufferedInputFile(watermarked_improved, filename=f"discount_{image_key}_improved_bg.png")
            photo_improved_wb = BufferedInputFile(watermarked_bw, filename=f"discount_{image_key}_improved_wb.png")

            messages = await bot.send_media_group(
                telegram_id,
                media=[
                    InputMediaPhoto(media=photo_bg, caption="Все 4 версии (с водяными знаками)", parse_mode="Markdown"),
                    InputMediaPhoto(media=photo_wb, caption=None),
                    InputMediaPhoto(media=photo_improved_bg, caption=None),
                    InputMediaPhoto(media=photo_improved_wb, caption=None)
                ]
            )
        else:
            photo_bg = BufferedInputFile(watermarked_bg, filename=f"discount_{image_key}_bg.png")
            photo_wb = BufferedInputFile(watermarked_wb, filename=f"discount_{image_key}_wb.png")

            messages = await bot.send_media_group(
                telegram_id,
                media=[
                    InputMediaPhoto(media=photo_bg, caption="Все версии (с водяными знаками)", parse_mode="Markdown"),
                    InputMediaPhoto(media=photo_wb, caption=None)
                ]
            )
        
        msg = await bot.send_message(
            telegram_id,
            message_text,
            reply_to_message_id=messages[-1].message_id,
            reply_markup=keyboard,
            parse_mode="Markdown"
        )

        logger.info(f"✅ Discount {price}₽ sent successfully to user {telegram_id} for image {image_key}")
        
        message_ids = [msg.message_id for msg in messages]
        message_ids.append(msg.message_id)
        return message_ids
        
    except Exception as e:
        logger.error(f"Failed to send discount to {telegram_id}: {e}", exc_info=True)
        return []

async def process_discounts():
    bot = Bot(token=settings.bot_token)
    engine = create_async_engine(
        settings.database_url.replace("postgresql://", "postgresql+asyncpg://"),
        echo=False,
        poolclass=NullPool,
    )
    async_session_maker = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    
    try:
        async with async_session_maker() as session:
            image_repo = ImageRepository(session)
            
            unpaid_images = await image_repo.get_unpaid_images_for_discount()
            
            now = datetime.now(timezone.utc)
            logger.info(f"Checking versions at {now}, found {len(unpaid_images)} unpaid images")
            
            for image in unpaid_images:
                if image.is_paid:
                    logger.info(f"Image {image.image_key} is paid, skipping")
                    continue
                
                telegram_id = image.user.telegram_id
                
                created_at = image.created_at
                if created_at.tzinfo is None:
                    created_at = created_at.replace(tzinfo=timezone.utc)
                
                elapsed = now - created_at
                elapsed_minutes = elapsed.total_seconds() / 60
                
                logger.info(f"Image {image.image_key}: elapsed={elapsed_minutes:.1f} min, "
                          f"improved_sent={image.improved_sent}, "
                          f"discount_290={image.discount_sent_290}, "
                          f"discount_190={image.discount_sent_190}, "
                          f"discount_99={image.discount_sent_99}")
                
                time_improved = 2
                time_290 = 4
                time_190 = 6
                time_99 = 8


                if (elapsed_minutes >= time_improved and 
                    not image.improved_sent and 
                    not image.is_paid):
                    
                    logger.info(f"📤 Creating improved version for {image.image_key}")
                    
                    if image.original_image:
                        try:
                            transparent_improved, bw_improved = await process_improved_version(image.original_image)
                            transparent_watermarked = ImageService.add_watermarks(transparent_improved)
                            bw_watermarked = ImageService.add_watermarks(bw_improved)
                            
                            await image_repo.save_improved_versions(
                                image.image_key,
                                transparent_watermarked,
                                bw_watermarked
                            )
                            
                            old_message_ids = await image_repo.get_last_message_ids(image.image_key)
                            
                            message_ids = await send_improved_offer(
                                bot, telegram_id, image.image_key,
                                transparent_watermarked, bw_watermarked,
                                "improved"
                            )
                            
                            
                            if message_ids:
                                await image_repo.save_improved_message_ids(image.image_key, message_ids)
                            
                            await image_repo.mark_discount_sent(image.image_key, 490)
                            await asyncio.sleep(0.5)
                            continue
                            
                        except Exception as e:
                            logger.error(f"Failed to create improved version: {e}")
                            continue

                # 2️⃣ 4 MINUT: 4 ta rasm (290₽)
                if (elapsed_minutes >= time_290 and 
                    image.improved_sent and
                    not image.discount_sent_290 and 
                    not image.is_paid):
                    
                    logger.info(f"📤 Sending 290₽ discount for {image.image_key}")
                    
                    
                    if image.watermarked_image_bg2 and image.watermarked_image_wb2:
                        message_ids = await send_discount_offer(
                            bot, telegram_id, image.image_key, 290,
                            image.watermarked_image_bg,
                            image.watermarked_image_wb,
                            image.watermarked_image_bg2,
                            image.watermarked_image_wb2
                        )

                    standard_message_ids = await image_repo.get_last_message_ids(image.image_key)
                    if standard_message_ids:
                        await delete_previous_messages(bot, telegram_id, standard_message_ids)
                    
                    improved_message_ids = await image_repo.get_improved_message_ids(image.image_key)
                    if improved_message_ids:
                        await delete_previous_messages(bot, telegram_id, improved_message_ids)
                        
                        if message_ids:
                            await image_repo.save_discount_message_ids(image.image_key, 290, message_ids)
                        
                        await image_repo.mark_discount_sent(image.image_key, 290)
                        await asyncio.sleep(0.5)
                        continue

                if (elapsed_minutes >= time_190 and 
                    image.improved_sent and
                    image.discount_sent_290 and
                    not image.discount_sent_190 and 
                    not image.is_paid):
                    
                    logger.info(f"📤 Sending 190₽ discount for {image.image_key}")
                    

                    if image.watermarked_image_bg2 and image.watermarked_image_wb2:
                        message_ids = await send_discount_offer(
                            bot, telegram_id, image.image_key, 190,
                            image.watermarked_image_bg,
                            image.watermarked_image_wb,
                            image.watermarked_image_bg2,
                            image.watermarked_image_wb2
                        )
                        
                    old_290_message_ids = await image_repo.get_discount_message_ids(image.image_key, 290)
                    if old_290_message_ids:
                        await delete_previous_messages(bot, telegram_id, old_290_message_ids)

                        if message_ids:
                            # 190₽ message ID'larni saqlash
                            await image_repo.save_discount_message_ids(image.image_key, 190, message_ids)
                        
                        await image_repo.mark_discount_sent(image.image_key, 190)
                        await asyncio.sleep(0.5)
                        continue
                
                if (elapsed_minutes >= time_99 and 
                    image.improved_sent and
                    image.discount_sent_290 and
                    image.discount_sent_190 and
                    not image.discount_sent_99 and
                    not image.is_paid):
                    
                    logger.info(f"📤 Sending 99₽ final discount for {image.image_key}")
                    
                    
                    if image.watermarked_image_bg2 and image.watermarked_image_wb2:
                        message_ids = await send_discount_offer(
                            bot, telegram_id, image.image_key, 99,
                            image.watermarked_image_bg,
                            image.watermarked_image_wb,
                            image.watermarked_image_bg2,
                            image.watermarked_image_wb2
                        )
                        
                    old_190_message_ids = await image_repo.get_discount_message_ids(image.image_key, 190)
                    if old_190_message_ids:
                        await delete_previous_messages(bot, telegram_id, old_190_message_ids)
                        if message_ids:
                            await image_repo.save_discount_message_ids(image.image_key, 99, message_ids)
                        
                        await image_repo.mark_discount_sent(image.image_key, 99)
                        await asyncio.sleep(0.5)
                        continue
            
            logger.info("✅ Version check task completed")
        
    except Exception as e:
        logger.error(f"❌ Error in process_discounts: {e}", exc_info=True)
    finally:
        await bot.session.close()
        await engine.dispose()


@celery_app.task(name='tasks.discount_tasks.send_improved_versions', bind=True)
def send_improved_versions(self):
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    try:
        loop.run_until_complete(process_discounts())
    finally:
        loop.close()
    logger.info("Improved versions task finished")