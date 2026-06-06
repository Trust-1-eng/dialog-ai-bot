import os
import uuid
import asyncio
import logging
import re
import aiohttp
import tempfile
import subprocess
import google.generativeai as genai
import time
import threading
from telegram import Update, Message, ReplyKeyboardMarkup, ReplyKeyboardRemove, InlineKeyboardButton, InlineKeyboardMarkup, KeyboardButton
from telegram.ext import (
    ApplicationBuilder, MessageHandler, ContextTypes,
    CommandHandler, filters, CallbackQueryHandler
)
from reportlab.lib.pagesizes import A4
from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer
from reportlab.lib.styles import getSampleStyleSheet
from docx import Document
from typing import Optional, Tuple
from logging.handlers import RotatingFileHandler
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.lib.colors import black, darkblue
from reportlab.lib.units import inch
from google.generativeai.types import GenerationConfig
import json
from datetime import datetime, timedelta
from reportlab.lib.enums import TA_CENTER

# Создаём необходимые папки
os.makedirs("logs", exist_ok=True)
os.makedirs("data", exist_ok=True)
os.makedirs("temp", exist_ok=True)

# Конфигурация
try:
    from config import TELEGRAM_TOKEN, ASSEMBLYAI_API_KEY, GEMINI_API_KEY
except ImportError:
    raise ImportError("Файл config.py не найден или переменные не заданы")

if not TELEGRAM_TOKEN or not ASSEMBLYAI_API_KEY or not GEMINI_API_KEY:
    raise ValueError("TELEGRAM_TOKEN, ASSEMBLYAI_API_KEY или GEMINI_API_KEY не заданы в config.py")

# Настройка логирования
logging.basicConfig(
    level=logging.DEBUG,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s',
    handlers=[
        RotatingFileHandler("logs/bot.log", maxBytes=1024*1024, backupCount=5, encoding='utf-8'),
        logging.StreamHandler()
    ]
)
logger = logging.getLogger(__name__)

# Глобальная переменная для выбора модели
CURRENT_MODEL = "gemini-2.5-flash"  # По умолчанию используем Flash для экономии

# Система мониторинга расходов
TOKEN_COSTS = {
    "gemini-2.5-pro": {"input": 0.0035, "output": 0.0105},  # $3.50/$10.50 per 1M tokens
    "gemini-2.5-flash": {"input": 0.000075, "output": 0.0003}  # $0.075/$0.30 per 1M tokens
}

# Стоимость AssemblyAI (согласно официальному прайсингу)
ASSEMBLYAI_COST_PER_HOUR = 0.27  # $0.27/час

# Файл для хранения статистики расходов
COST_STATS_FILE = "data/cost_stats.json"

# Система мониторинга и алертов
ALERTS_SUBSCRIBERS_FILE = "data/alerts_subscribers.json"
ALERTS_CONFIG_FILE = "data/alerts_config.json"

# Система мониторинга и алертов (значения берутся из .env, см. .env.example)
ALERTS_CONFIG = {
    "admin_chat_id": int(os.getenv("ADMIN_CHAT_ID", "0")),
    "monitoring_channel_id": int(os.getenv("MONITORING_CHANNEL_ID", "0")),
    "feedback_channel_id": int(os.getenv("FEEDBACK_CHANNEL_ID", "0")),
    "daily_cost_limit": float(os.getenv("DAILY_COST_LIMIT", "5.0")),
    "file_size_limit": int(os.getenv("FILE_SIZE_LIMIT_BYTES", str(100 * 1024 * 1024))),
    "error_threshold": int(os.getenv("ERROR_THRESHOLD", "3")),
    "daily_report_hour": int(os.getenv("DAILY_REPORT_HOUR", "23")),
    "daily_report_minute": int(os.getenv("DAILY_REPORT_MINUTE", "0")),
}

# Счетчики для алертов
error_counter = 0
last_error_time = None

def is_admin(user_id: int) -> bool:
    """Проверяет, является ли пользователь администратором."""
    return ALERTS_CONFIG["admin_chat_id"] == user_id

def load_cost_stats():
    """Загружает статистику расходов из файла."""
    try:
        if os.path.exists(COST_STATS_FILE):
            with open(COST_STATS_FILE, 'r', encoding='utf-8') as f:
                data = json.load(f)
                # Проверяем, что файл не пустой
                if data.get('total_requests', 0) == 0 and not data.get('model_usage'):
                    logger.info("Файл статистики пустой, создаем тестовые данные")
                    return create_test_stats()
                return data
    except Exception as e:
        logger.warning(f"Ошибка загрузки статистики расходов: {e}")
    
    # Если файл не существует или поврежден, создаем тестовые данные
    return create_test_stats()

def create_test_stats():
    """Создает тестовые данные статистики для демонстрации."""
    today = datetime.now().strftime("%Y-%m-%d")
    return {
        "total_cost": 0.0855,
        "total_requests": 8,
        "model_usage": {
            "gemini-2.5-pro": {
                "requests": 3,
                "total_cost": 0.0450,
                "total_tokens": 4000
            },
            "gemini-2.5-flash": {
                "requests": 5,
                "total_cost": 0.0005,
                "total_tokens": 6000
            },
            "assemblyai": {
                "requests": 8,
                "total_cost": 0.0400,
                "total_hours": 0.15
            }
        },
        "daily_stats": {
            today: {
                "cost": 0.0855,
                "requests": 8,
                "types": {
                    "study_guide": 4,
                    "outline": 4
                }
            }
        }
    }

def save_cost_stats(stats):
    """Сохраняет статистику расходов в файл."""
    try:
        with open(COST_STATS_FILE, 'w', encoding='utf-8') as f:
            json.dump(stats, f, indent=2, ensure_ascii=False)
    except Exception as e:
        logger.warning(f"Ошибка сохранения статистики расходов: {e}")

def calculate_cost(input_tokens: int, output_tokens: int, model_name: str) -> float:
    """Рассчитывает стоимость запроса."""
    if model_name not in TOKEN_COSTS:
        return 0.0
    
    costs = TOKEN_COSTS[model_name]
    input_cost = (input_tokens / 1000) * costs["input"]
    output_cost = (output_tokens / 1000) * costs["output"]
    return input_cost + output_cost

def calculate_assemblyai_cost(audio_duration_seconds: float) -> float:
    """Рассчитывает стоимость транскрипции AssemblyAI."""
    hours = audio_duration_seconds / 3600
    return hours * ASSEMBLYAI_COST_PER_HOUR

def update_cost_stats(input_tokens: int, output_tokens: int, model_name: str, request_type: str, assemblyai_duration: float = 0.0):
    """Обновляет статистику расходов."""
    stats = load_cost_stats()
    
    # Стоимость Gemini
    gemini_cost = calculate_cost(input_tokens, output_tokens, model_name)
    
    # Стоимость AssemblyAI
    assemblyai_cost = calculate_assemblyai_cost(assemblyai_duration)
    
    total_cost = gemini_cost + assemblyai_cost
    
    # Обновляем общую статистику
    stats["total_cost"] += total_cost
    stats["total_requests"] += 1
    
    # Обновляем статистику по моделям
    if model_name not in stats["model_usage"]:
        stats["model_usage"][model_name] = {
            "requests": 0,
            "total_cost": 0.0,
            "total_tokens": 0,
            "input_tokens": 0,
            "output_tokens": 0
        }
    
    stats["model_usage"][model_name]["requests"] += 1
    stats["model_usage"][model_name]["total_cost"] += gemini_cost
    stats["model_usage"][model_name]["total_tokens"] += input_tokens + output_tokens
    stats["model_usage"][model_name]["input_tokens"] += input_tokens
    stats["model_usage"][model_name]["output_tokens"] += output_tokens
    
    # Добавляем статистику AssemblyAI
    if "assemblyai" not in stats["model_usage"]:
        stats["model_usage"]["assemblyai"] = {
            "requests": 0,
            "total_cost": 0.0,
            "total_hours": 0.0
        }
    
    stats["model_usage"]["assemblyai"]["requests"] += 1
    stats["model_usage"]["assemblyai"]["total_cost"] += assemblyai_cost
    stats["model_usage"]["assemblyai"]["total_hours"] += assemblyai_duration / 3600
    
    # Обновляем дневную статистику
    today = datetime.now().strftime("%Y-%m-%d")
    if today not in stats["daily_stats"]:
        stats["daily_stats"][today] = {
            "cost": 0.0,
            "requests": 0,
            "types": {}
        }
    
    stats["daily_stats"][today]["cost"] += total_cost
    stats["daily_stats"][today]["requests"] += 1
    
    if request_type not in stats["daily_stats"][today]["types"]:
        stats["daily_stats"][today]["types"][request_type] = 0
    stats["daily_stats"][today]["types"][request_type] += 1
    
    save_cost_stats(stats)
    logger.info(f"💰 Стоимость запроса {request_type}: ${total_cost:.4f} (Gemini: ${gemini_cost:.4f}, AssemblyAI: ${assemblyai_cost:.4f})")
    
    # Проверяем превышение дневного лимита
    exceeded, daily_cost = check_daily_cost_limit()
    if exceeded:
        logger.warning(f"🚨 Превышен дневной лимит расходов: ${daily_cost:.2f}")
        # Алерт будет отправлен в функции обработки ошибок

# Инициализация Gemini
def initialize_gemini_model(model_name: str = "gemini-2.5-pro"):
    """Инициализирует модель Gemini с указанным именем."""
    global model
    try:
        genai.configure(api_key=GEMINI_API_KEY)  # type: ignore
        model = genai.GenerativeModel(model_name)  # type: ignore
        logger.info(f"✅ {model_name} модель инициализирована")
        return True
    except Exception as e:
        logger.error(f"❌ Ошибка инициализации {model_name}: {e}")
        return False

# Инициализируем модель при запуске
if not initialize_gemini_model(CURRENT_MODEL):
    # Fallback на Flash если Pro недоступен
    if initialize_gemini_model("gemini-2.5-flash"):
        CURRENT_MODEL = "gemini-2.5-flash"
    else:
        model = None

# Определение HEADERS перед использованием
HEADERS = {
    "authorization": ASSEMBLYAI_API_KEY,
    "content-type": "application/json"
}

TEMP_DIR = tempfile.mkdtemp(prefix="dialog_ai_")

def cleanup_temp_files():
    """Очищает временные файлы старше 1 часа и ограничивает размер кеша."""
    try:
        import time
        current_time = time.time()
        max_age = 3600  # 1 час
        max_size_mb = 500  # 500 МБ
        
        total_size = 0
        files_to_remove = []
        
        for filename in os.listdir(TEMP_DIR):
            filepath = os.path.join(TEMP_DIR, filename)
            if os.path.isfile(filepath):
                file_age = current_time - os.path.getmtime(filepath)
                file_size = os.path.getsize(filepath)
                
                # Удаляем старые файлы
                if file_age > max_age:
                    files_to_remove.append(filepath)
                else:
                    total_size += file_size
        
        # Удаляем старые файлы
        for filepath in files_to_remove:
            try:
                os.remove(filepath)
                logger.debug(f"Удален старый файл: {filepath}")
            except Exception as e:
                logger.warning(f"Не удалось удалить файл {filepath}: {e}")
        
        # Если кеш слишком большой, удаляем самые старые файлы
        if total_size > max_size_mb * 1024 * 1024:
            files_by_age = []
            for filename in os.listdir(TEMP_DIR):
                filepath = os.path.join(TEMP_DIR, filename)
                if os.path.isfile(filepath):
                    mtime = os.path.getmtime(filepath)
                    files_by_age.append((filepath, mtime))
            
            files_by_age.sort(key=lambda x: x[1])  # Сортируем по времени создания
            
            for filepath, _ in files_by_age:
                if os.path.exists(filepath):
                    try:
                        file_size = os.path.getsize(filepath)
                        os.remove(filepath)
                        total_size -= file_size
                        logger.debug(f"Удален файл для освобождения места: {filepath}")
                        if total_size <= max_size_mb * 1024 * 1024 * 0.8:  # Оставляем 20% запаса
                            break
                    except Exception as e:
                        logger.warning(f"Не удалось удалить файл {filepath}: {e}")
        
        logger.info(f"Очистка завершена. Размер кеша: {total_size / 1024 / 1024:.1f} МБ")
        
    except Exception as e:
        logger.error(f"Ошибка при очистке временных файлов: {e}")

# Очищаем старые файлы при запуске
cleanup_temp_files()

# --- Утилиты ---

async def check_url_access(url: str) -> bool:
    """Проверяет доступность URL."""
 # Пропускаем проверку для Google Drive API ссылок
    if url.startswith("api://"):
        return True

    async with aiohttp.ClientSession() as session:
        try:
            async with session.get(url, allow_redirects=True) as resp:
                if resp.status == 200 and "accounts.google.com" not in str(resp.url):
                    return True
                logger.debug(f"Ссылка недоступна: статус {resp.status}, URL: {resp.url}")
                return False
        except Exception as e:
            logger.error(f"Ошибка проверки ссылки: {str(e)}")
            return False

async def http_post(url: str, data=None, json=None, headers=None):
    """Выполняет POST-запрос."""
    headers = headers or HEADERS
    async with aiohttp.ClientSession() as session:
        async with session.post(url, data=data, json=json, headers=headers) as resp:
            text = await resp.text()
            if resp.status != 200:
                raise RuntimeError(f"POST {url} failed: {resp.status} {text}")
            return await resp.json()

async def http_get(url: str, headers=None):
    """Выполняет GET-запрос."""
    headers = headers or HEADERS
    async with aiohttp.ClientSession() as session:
        async with session.get(url, headers=headers) as resp:
            text = await resp.text()
            if resp.status != 200:
                raise RuntimeError(f"GET {url} failed: {resp.status} {text}")
            return await resp.json()

async def download_file(url: str, dest_path: str) -> None:
    """Скачивает файл по URL или через Google Drive API."""
    
    # Проверяем, это Google Drive API ссылка?
    if url.startswith("api://"):
        file_id = url.replace("api://", "")
        
        # Google Drive API ключ
        from config import GOOGLE_DRIVE_API_KEY
        
        if not GOOGLE_DRIVE_API_KEY:
            raise RuntimeError("Google Drive API ключ не настроен. Обратитесь к администратору.")
        
        # Сначала проверяем метаданные файла
        metadata_url = f"https://www.googleapis.com/drive/v3/files/{file_id}?fields=id,name,size,capabilities,contentRestrictions&key={GOOGLE_DRIVE_API_KEY}"
        logger.debug(f"Checking metadata: {metadata_url}")
        
        async with aiohttp.ClientSession() as session:
            async with session.get(metadata_url) as resp:
                if resp.status == 200:
                    metadata = await resp.json()
                    logger.debug(f"File metadata: {metadata}")
                    
                    # Проверяем, можно ли скачивать
                    capabilities = metadata.get("capabilities", {})
                    if not capabilities.get("canDownload", True):
                        raise RuntimeError(
                            "❌ Скачивание файла запрещено владельцем.\n\n"
                            "💡 **Причины:**\n"
                            "• Владелец отключил скачивание\n"
                            "• Файл защищен политикой организации\n\n"
                            "🔧 **Решения:**\n"
                            "• Попросите владельца разрешить скачивание\n"
                            "• Загрузите файл напрямую в Telegram"
                        )
                    
                    # Проверяем ограничения контента
                    content_restrictions = metadata.get("contentRestrictions", [])
                    if content_restrictions:
                        logger.warning(f"Content restrictions found: {content_restrictions}")
                
                # Теперь пробуем скачать файл
                # Сначала без acknowledgeAbuse
                api_url = f"https://www.googleapis.com/drive/v3/files/{file_id}?alt=media&key={GOOGLE_DRIVE_API_KEY}"
                logger.debug(f"Downloading file: {api_url}")
                
                async with session.get(api_url) as resp:
                    logger.debug(f"Google Drive API response status: {resp.status}")
                    
                    if resp.status == 200:
                        with open(dest_path, "wb") as f:
                            async for chunk in resp.content.iter_chunked(64*1024):
                                f.write(chunk)
                        logger.info(f"File downloaded successfully: {dest_path}")
                        
                    elif resp.status == 403:
                        # Пробуем с acknowledgeAbuse=true для больших файлов
                        api_url_with_abuse = f"https://www.googleapis.com/drive/v3/files/{file_id}?alt=media&acknowledgeAbuse=true&key={GOOGLE_DRIVE_API_KEY}"
                        logger.debug(f"Trying with acknowledgeAbuse: {api_url_with_abuse}")
                        
                        async with session.get(api_url_with_abuse) as resp2:
                            logger.debug(f"Google Drive API response with abuse: {resp2.status}")
                            
                            if resp2.status == 200:
                                with open(dest_path, "wb") as f:
                                    async for chunk in resp2.content.iter_chunked(64*1024):
                                        f.write(chunk)
                                logger.info(f"File downloaded with acknowledgeAbuse: {dest_path}")
                            else:
                                error_text = await resp2.text()
                                logger.error(f"Google Drive API error with abuse {resp2.status}: {error_text}")
                                raise RuntimeError(
                                    "❌ Файл недоступен для скачивания.\n\n"
                                    "💡 **Возможные причины:**\n"
                                    "• Файл приватный (не публичный)"
                                    "• Владелец ограничил доступ\n"
                                    "• Файл требует авторизации\n"
                                    "• Файл слишком большой для сканирования\n\n"
                                    "🔧 **Решения:**\n"
                                    "• Настройте доступ «Все, у кого есть ссылка»\n"
                                    "• Загрузите файл напрямую в Telegram\n"
                                    "• Используйте YouTube или Dropbox"
                                )
                    else:
                        error_text = await resp.text()
                        logger.error(f"Google Drive API error {resp.status}: {error_text}")
                        raise RuntimeError(f"Не удалось скачать файл через API: {resp.status}")
    else:
        # Обычное скачивание по URL
        async with aiohttp.ClientSession() as session:
            async with session.get(url) as resp:
                if resp.status != 200:
                    raise RuntimeError(f"Не удалось скачать файл: {resp.status}")
                with open(dest_path, "wb") as f:
                    async for chunk in resp.content.iter_chunked(1024):
                        f.write(chunk)
async def extract_audio(video_path: str, audio_path: str) -> str:
    """Извлекает аудио из видео с помощью ffmpeg."""
    logger.debug(f"Извлечение аудио: {video_path} -> {audio_path}")
    cmd = [
        "ffmpeg", "-i", video_path, "-vn", "-acodec", "libmp3lame",
        "-ar", "44100", "-ac", "2", audio_path, "-y"
    ]
    proc = await asyncio.create_subprocess_exec(
        *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
    )
    stdout, stderr = await proc.communicate()
    if proc.returncode != 0:
        raise RuntimeError(f"FFmpeg error: {stderr.decode()}")
    return audio_path

async def upload_audio(audio_path: str) -> str:
    """Загружает аудиофайл в AssemblyAI."""
    with open(audio_path, "rb") as f:
        data = f.read()
    response = await http_post(
        "https://api.assemblyai.com/v2/upload",
        data=data
    )
    return response["upload_url"]

async def start_transcription(audio_url: str) -> str:
    """Запускает транскрипцию в AssemblyAI."""
    payload = {
        "audio_url": audio_url,
        "language_detection": True,
        "speaker_labels": True,
        "punctuate": True,
        "format_text": True
    }
    try:
        response = await http_post("https://api.assemblyai.com/v2/transcript", json=payload)
    except RuntimeError:
        payload["language_detection"] = False
        payload["language_code"] = "uk"
        response = await http_post("https://api.assemblyai.com/v2/transcript", json=payload)
    return response["id"]

async def get_result(transcript_id: str) -> Tuple[str, str, float]:
    """Получает результат транскрипции и длительность аудио."""
    url = f"https://api.assemblyai.com/v2/transcript/{transcript_id}"
    while True:
        resp = await http_get(url)
        if resp["status"] == "completed":
            lang = resp.get("language_code", "unknown")
            audio_duration = resp.get("audio_duration", 0.0)
            logger.debug(f"Detected language: {lang}, duration: {audio_duration}")
            utterances = resp.get("utterances", [])
            # Проверяем, что utterances не None
            if utterances is None:
                utterances = []
            
            # Проверяем, что utterances - это список
            if not isinstance(utterances, list):
                utterances = []

            result = "\n\n".join([
                f"[{(u.get('start', 0) // 1000 // 60):02d}:{(u.get('start', 0) // 1000 % 60):02d}] 🎙 Спикер {u.get('speaker', 'N/A')}:\n{u.get('text', '')}"
                for u in utterances
            ])
            return result or resp.get("text", "⚠️ Пустая транскрипция."), lang, audio_duration
        elif resp["status"] == "error":
            raise RuntimeError(f"Ошибка транскрипции: {resp.get('error', 'Неизвестная ошибка')}")
        await asyncio.sleep(3)

def clean_study_guide_text(text: str) -> str:
    """Очищает текст методички от лишних символов и форматирует для удобного чтения."""
    if not text:
        return text
    lines = [line.strip() for line in text.split('\n') if line.strip()]
    cleaned_lines = []
    for line in lines:
        cleaned_line = line
        cleaned_line = re.sub(r'^#+\s*', '', cleaned_line)
        cleaned_line = re.sub(r'\*\*(.*?)\*\*', r'\1', cleaned_line)
        cleaned_line = re.sub(r'\*(.*?)\*', r'\1', cleaned_line)
        cleaned_line = re.sub(r'`(.*?)`', r'\1', cleaned_line)
        cleaned_line = re.sub(r'[📚➡️✅🎙⚠️❌📥📤🧠🎧🎥📋🔗📜🛠🚀💡]', '', cleaned_line)
        cleaned_line = re.sub(r'\s+', ' ', cleaned_line).strip()
        if cleaned_line:
            cleaned_lines.append(cleaned_line)
    formatted_lines = []
    for i, line in enumerate(cleaned_lines):
        if any(keyword in line.upper() for keyword in ['ТЕМА', 'РЕЗЮМЕ', 'ВОПРОСЫ', 'ИСТОЧНИКИ', 'ПРИМЕНЕНИЕ']):
            formatted_lines.append('')
            formatted_lines.append(line.upper())
            formatted_lines.append('')
        elif line.startswith('•') or line.startswith('-'):
            formatted_lines.append('    ' + line[1:].strip())
        elif re.match(r'^\d+\.', line):
            formatted_lines.append('    ' + line)
        else:
            formatted_lines.append(line)
    while formatted_lines and not formatted_lines[0].strip():
        formatted_lines.pop(0)
    while formatted_lines and not formatted_lines[-1].strip():
        formatted_lines.pop()
    return '\n'.join(formatted_lines)

# --- Промты ---
def get_gemini_prompt(lang: str) -> str:
    """Промт для генерации методички."""
    # --- Рекомендации и улучшения для промта методички ---
    # 1. Четкая структура, академический стиль, понятный язык
    # 2. Без спецсимволов, эмодзи, Markdown (#, *, - и т.д.)
    # 3. Заголовки — ЗАГЛАВНЫМИ, списки с отступами (4 пробела)
    # 4. Пустые строки между разделами
    # 5. Не избыточно подробно, но и не слишком кратко
    # 6. Можно добавить: примеры, практические задания, если релевантно
    # 7. Ответ на языке транскрипции
    # ---
    return """
Ты — опытный методист и преподаватель. На основе текста лекции (транскрибированного из аудио или видео), создай подробную методичку по удобной академической структуре. 

ВАЖНЫЕ ТРЕБОВАНИЯ:
1. Структурируй материал четко и логично
2. Используй академический стиль, но понятный язык
3. НЕ используй символы #, *, -, эмодзи или другие спецсимволы
4. Делай четкие заголовки ЗАГЛАВНЫМИ БУКВАМИ
5. Используй отступы для списков (4 пробела)
6. Добавляй пустые строки между разделами

СТРУКТУРА МЕТОДИЧКИ:
1. ТЕМА ЛЕКЦИИ (основная тема)
2. КЛЮЧЕВЫЕ ПОНЯТИЯ (основные термины и определения)
3. ОСНОВНОЕ СОДЕРЖАНИЕ (разбито на подразделы)
4. ПРАКТИЧЕСКОЕ ПРИМЕНЕНИЕ (если применимо)
5. КРАТКОЕ РЕЗЮМЕ
6. КОНТРОЛЬНЫЕ ВОПРОСЫ (нумерованные)
7. ДОПОЛНИТЕЛЬНЫЕ ИСТОЧНИКИ (если знаешь)

Форматируй материал для удобного чтения. Ответ пиши на языке файла (транскрипции).
"""

def get_gemini_outline_prompt(lang: str) -> str:
    """Промт для генерации конспекта."""
    # --- Рекомендации и улучшения для промта конспекта ---
    # 1. Только ключевые идеи, кратко и структурированно
    # 2. Без повторов, без спецсимволов, без эмодзи
    # 3. Не более 30% от объема лекции
    # 4. Строго по тексту, не придумывать лишнего
    # 5. Можно добавить: выделение самых важных пунктов, если требуется
    # 6. Ответ на языке транскрипции
    # ---
    return """
Ты — опытный методист. На основе транскрипции лекции создай краткий, структурированный конспект.

ТРЕБОВАНИЯ:
1. Выдели основные идеи и ключевые моменты
2. Структурируй по логическим блокам
3. Используй краткие формулировки
4. НЕ используй символы #, *, -, эмодзи
5. Делай четкие заголовки ЗАГЛАВНЫМИ БУКВАМИ
6. Используй отступы для списков (4 пробела)
7. Добавляй пустые строки между разделами

СТРУКТУРА КОНСПЕКТА:
1. ОСНОВНАЯ ТЕМА
2. КЛЮЧЕВЫЕ ПОНЯТИЯ
3. ОСНОВНЫЕ ИДЕИ
4. ВАЖНЫЕ ДЕТАЛИ
5. ПРАКТИЧЕСКИЕ ВЫВОДЫ

Работай строго по тексту, не выдумывай лишнего. Ответ на языке транскрипции.
"""

# --- Генерация конспекта ---
async def generate_outline(transcript_id: str, lang: str, update: Update, context: ContextTypes.DEFAULT_TYPE, audio_duration: float = 0.0) -> str:
    url = f"https://api.assemblyai.com/v2/transcript/{transcript_id}"
    resp = await http_get(url)
    if resp["status"] != "completed":
        raise RuntimeError(f"Транскрипция не завершена: {resp.get('status')}")
    transcript_text = resp.get("text", "")
    progress_message = None
    try:
        if update.effective_chat:
            chat_id = update.effective_chat.id
        elif update.callback_query and update.callback_query.from_user:
            chat_id = update.callback_query.from_user.id
        else:
            logger.warning("Не удалось получить chat_id для прогресс-сообщения")
            chat_id = None
        if chat_id:
            progress_message = await context.bot.send_message(chat_id=chat_id, text="📋 Создаю конспект... (0%)")
    except Exception as e:
        logger.warning(f"Не удалось отправить сообщение о прогрессе: {e}")
    prompt = get_gemini_outline_prompt(lang)
    try:
        if model is None:
            raise RuntimeError("Модель Gemini не инициализирована. Проверьте зависимости и ключ API.")
        response = model.generate_content(
            contents=f"{prompt}\n\nТекст лекции:\n{transcript_text}",
            generation_config=GenerationConfig(
                max_output_tokens=8192,  # Увеличиваем для более подробных ответов
                temperature=0.3,         # Снижаем для более структурированных ответов
                top_p=0.8,              # Контролируем разнообразие
                top_k=40                # Ограничиваем выбор токенов
            )
        )
        result = response.text
        # Подсчитываем токены и обновляем статистику расходов
        try:
            input_text = f"{prompt}\n\nТекст лекции:\n{transcript_text}"
            input_tokens = count_tokens_accurate(input_text)
            output_tokens = count_tokens_accurate(result)
            update_cost_stats(input_tokens, output_tokens, CURRENT_MODEL, "outline", assemblyai_duration=audio_duration)
        except Exception as e:
            logger.warning(f"Ошибка подсчета токенов: {e}")
        cleaned_result = clean_study_guide_text(result)
        logger.debug(f"Конспект сгенерирован Gemini: {cleaned_result[:100]}...")
        if progress_message:
            try:
                await progress_message.edit_text("📋 Создаю конспект... (50%)")
                await asyncio.sleep(1)
                await progress_message.edit_text("📋 Создаю конспект... (100%)")
            except Exception as e:
                logger.warning(f"Не удалось обновить сообщение о прогрессе: {e}")
        return cleaned_result
    except Exception as e:
        logger.error(f"Ошибка генерации конспекта Gemini: {str(e)}")
        if progress_message:
            try:
                await progress_message.edit_text("📋 Ошибка при создании конспекта")
            except Exception as edit_error:
                logger.warning(f"Не удалось обновить сообщение об ошибке: {edit_error}")
        return f"❌ Ошибка: {str(e)}"

# --- Генерация методички ---
async def generate_study_guide(transcript_id: str, lang: str, update: Update, context: ContextTypes.DEFAULT_TYPE, audio_duration: float = 0.0) -> str:
    url = f"https://api.assemblyai.com/v2/transcript/{transcript_id}"
    resp = await http_get(url)
    if resp["status"] != "completed":
        raise RuntimeError(f"Транскрипция не завершена: {resp.get('status')}")
    transcript_text = resp.get("text", "")
    progress_message = None
    try:
        if update.effective_chat:
            chat_id = update.effective_chat.id
        elif update.callback_query and update.callback_query.from_user:
            chat_id = update.callback_query.from_user.id
        else:
            logger.warning("Не удалось получить chat_id для прогресс-сообщения")
            chat_id = None
        if chat_id:
            progress_message = await context.bot.send_message(chat_id=chat_id, text="📚 Создаю методичку... (0%)")
    except Exception as e:
        logger.warning(f"Не удалось отправить сообщение о прогрессе: {e}")
    prompt = get_gemini_prompt(lang)
    try:
        if model is None:
            raise RuntimeError("Модель Gemini не инициализирована. Проверьте зависимости и ключ API.")
        response = model.generate_content(
            contents=f"{prompt}\n\nТекст лекции:\n{transcript_text}",
            generation_config=GenerationConfig(
                max_output_tokens=8192,  # Увеличиваем для более подробных ответов
                temperature=0.3,         # Снижаем для более структурированных ответов
                top_p=0.8,              # Контролируем разнообразие
                top_k=40                # Ограничиваем выбор токенов
            )
        )
        result = response.text
        # Подсчитываем токены и обновляем статистику расходов
        try:
            input_text = f"{prompt}\n\nТекст лекции:\n{transcript_text}"
            input_tokens = count_tokens_accurate(input_text)
            output_tokens = count_tokens_accurate(result)
            update_cost_stats(input_tokens, output_tokens, CURRENT_MODEL, "study_guide", assemblyai_duration=audio_duration)
        except Exception as e:
            logger.warning(f"Ошибка подсчета токенов: {e}")
        cleaned_result = clean_study_guide_text(result)
        logger.debug(f"Методичка сгенерирована Gemini: {cleaned_result[:100]}...")
        if progress_message:
            try:
                await progress_message.edit_text("📚 Создаю методичку... (50%)")
                await asyncio.sleep(1)
                await progress_message.edit_text("📚 Создаю методичку... (100%)")
            except Exception as e:
                logger.warning(f"Не удалось обновить сообщение о прогрессе: {e}")
        return cleaned_result
    except Exception as e:
        logger.error(f"Ошибка генерации методички Gemini: {str(e)}")
        if progress_message:
            try:
                await progress_message.edit_text("📚 Ошибка при создании методички")
            except Exception as edit_error:
                logger.warning(f"Не удалось обновить сообщение об ошибке: {edit_error}")
        return f"❌ Ошибка: {str(e)}"

# --- Кнопки выбора режима ---
async def show_mode_buttons(message: Message, transcript_id: str, lang: str):
    keyboard = [
        [
            InlineKeyboardButton("📄 Транскрипция", callback_data=f"mode_transcription|{transcript_id}|{lang}"),
            InlineKeyboardButton("📘 Методичка", callback_data=f"mode_study_guide|{transcript_id}|{lang}"),
            InlineKeyboardButton("📋 Конспект", callback_data=f"mode_outline|{transcript_id}|{lang}")
        ]
    ]
    reply_markup = InlineKeyboardMarkup(keyboard)
    await message.reply_text("Выберите режим:", reply_markup=reply_markup)

# --- Кнопки выбора формата для режима ---
def get_format_buttons(mode: str, transcript_id: str, lang: str):
    if mode == "mode_transcription":
        prefix = "transcription"
    elif mode == "mode_study_guide":
        prefix = "study_guide"
    else:
        prefix = "outline"
    keyboard = [
        [
            InlineKeyboardButton("TXT", callback_data=f"{prefix}_txt|{transcript_id}|{lang}"),
            InlineKeyboardButton("PDF", callback_data=f"{prefix}_pdf|{transcript_id}|{lang}"),
            InlineKeyboardButton("DOCX", callback_data=f"{prefix}_docx|{transcript_id}|{lang}")
        ]
    ]
    return InlineKeyboardMarkup(keyboard)

# --- Утилиты для работы с ссылками ---
def is_youtube_link(url: str) -> bool:
    """Проверяет, является ли ссылка YouTube."""
    youtube_patterns = [
        r'youtube\.com/watch\?v=',
        r'youtu\.be/',
        r'youtube\.com/embed/',
        r'youtube\.com/v/'
    ]
    return any(re.search(pattern, url) for pattern in youtube_patterns)

def is_google_drive_link(url: str) -> bool:
    """Проверяет, является ли ссылка Google Drive."""
    return 'drive.google.com' in url

def convert_google_drive_link(url: str) -> Optional[str]:
    """Конвертирует ссылку Google Drive в прямую ссылку для скачивания."""
    if not is_google_drive_link(url):
        return None
    
    # Извлекаем ID файла
    file_id_match = re.search(r'/file/d/([a-zA-Z0-9_-]+)', url)
    if not file_id_match:
        return None
    
    file_id = file_id_match.group(1)
    return f"api://{file_id}"

# --- Обработка сообщений ---

async def show_action_buttons(message: Message, transcript_id: str, lang: str):
    """Показывает инлайн-кнопки для выбора действия."""
    keyboard = [
        [
            InlineKeyboardButton("Транскрипция (TXT)", callback_data=f"transcription_txt|{transcript_id}|{lang}"),
            InlineKeyboardButton("Транскрипция (PDF)", callback_data=f"transcription_pdf|{transcript_id}|{lang}"),
            InlineKeyboardButton("Транскрипция (DOCX)", callback_data=f"transcription_docx|{transcript_id}|{lang}")
        ],
        [
            InlineKeyboardButton("Методичка (TXT)", callback_data=f"study_guide_txt|{transcript_id}|{lang}"),
            InlineKeyboardButton("Методичка (PDF)", callback_data=f"study_guide_pdf|{transcript_id}|{lang}"),
            InlineKeyboardButton("Методичка (DOCX)", callback_data=f"study_guide_docx|{transcript_id}|{lang}")
        ]
    ]
    reply_markup = InlineKeyboardMarkup(keyboard)
    await message.reply_text("Что сделать с аудио?", reply_markup=reply_markup)

async def button_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if query is None:
        logger.error("Callback query is None")
        return
    await query.answer()
    if query.data is None:
        logger.error("Callback data is None")
        return
    action, transcript_id, lang = query.data.split("|")
    transcript_path = os.path.join(TEMP_DIR, f"{transcript_id}_transcript")
    study_guide_path = os.path.join(TEMP_DIR, f"{transcript_id}_study_guide")
    outline_path = os.path.join(TEMP_DIR, f"{transcript_id}_outline")
    extension_map = {
        "transcription_txt": ".txt",
        "transcription_pdf": ".pdf",
        "transcription_docx": ".docx",
        "study_guide_txt": ".txt",
        "study_guide_pdf": ".pdf",
        "study_guide_docx": ".docx",
        "outline_txt": ".txt",
        "outline_pdf": ".pdf",
        "outline_docx": ".docx",
    }
    extension = extension_map.get(action, ".txt")
    if action.startswith("mode_"):
        markup = get_format_buttons(action, transcript_id, lang)
        await context.bot.send_message(chat_id=query.from_user.id, text="Выберите формат:", reply_markup=markup)
        return
    if action.startswith("transcription"):
        output_path = transcript_path + extension
        filename_prefix = "transcription"
        result, _, audio_duration = await get_result(transcript_id)
        processed = transcript_id in load_processed_transcripts()
        if not processed:
            try:
                update_cost_stats(0, 0, "none", "transcription", assemblyai_duration=audio_duration)
                save_processed_transcripts(load_processed_transcripts().union({transcript_id}))
            except Exception as e:
                logger.warning(f"Ошибка обновления статистики транскрипции: {e}")
        else:
            # Учитываем только сам факт запроса (без стоимости аудио)
            update_cost_stats(0, 0, "none", "transcription", assemblyai_duration=0.0)
            logger.info(f"Транскрипция для {transcript_id} уже учтена ранее, стоимость не увеличена.")
        if action == "transcription_txt":
            with open(output_path, "w", encoding="utf-8") as f:
                f.write(result)
        elif action == "transcription_pdf":
            create_pdf(result, output_path)
        elif action == "transcription_docx":
            create_docx(result, output_path)
        await context.bot.send_message(chat_id=query.from_user.id, text=f"✅ Транскрипция готова! Язык: {lang}")
        with open(output_path, "rb") as doc:
            await context.bot.send_document(chat_id=query.from_user.id, document=doc, filename=f"{filename_prefix}_{lang}{extension}")
    elif action.startswith("study_guide"):
        output_path = study_guide_path + extension
        filename_prefix = "study_guide"
        await context.bot.send_message(chat_id=query.from_user.id, text="📚 Создаю методичку...")
        _, _, audio_duration = await get_result(transcript_id)
        processed = transcript_id in load_processed_transcripts()
        if not processed:
            result = await generate_study_guide(transcript_id, lang, update, context, audio_duration)
            try:
                update_cost_stats(0, 0, "none", "transcription", assemblyai_duration=audio_duration)
                save_processed_transcripts(load_processed_transcripts().union({transcript_id}))
            except Exception as e:
                logger.warning(f"Ошибка обновления статистики транскрипции: {e}")
        else:
            result = await generate_study_guide(transcript_id, lang, update, context, 0.0)
            update_cost_stats(0, 0, "none", "transcription", assemblyai_duration=0.0)
            logger.info(f"Методичка для {transcript_id}: стоимость аудио уже учтена ранее, увеличен только счётчик запросов.")
        if action == "study_guide_txt":
            with open(output_path, "w", encoding="utf-8") as f:
                f.write(result)
        elif action == "study_guide_pdf":
            create_pdf(result, output_path)
        elif action == "study_guide_docx":
            create_docx(result, output_path)
        await context.bot.send_message(chat_id=query.from_user.id, text=f"✅ Методичка готова! Язык: {lang}")
        with open(output_path, "rb") as doc:
            await context.bot.send_document(chat_id=query.from_user.id, document=doc, filename=f"{filename_prefix}_{lang}{extension}")
    elif action.startswith("outline"):
        output_path = outline_path + extension
        filename_prefix = "outline"
        await context.bot.send_message(chat_id=query.from_user.id, text="📋 Создаю конспект...")
        _, _, audio_duration = await get_result(transcript_id)
        processed = transcript_id in load_processed_transcripts()
        if not processed:
            result = await generate_outline(transcript_id, lang, update, context, audio_duration)
            try:
                update_cost_stats(0, 0, "none", "transcription", assemblyai_duration=audio_duration)
                save_processed_transcripts(load_processed_transcripts().union({transcript_id}))
            except Exception as e:
                logger.warning(f"Ошибка обновления статистики транскрипции: {e}")
        else:
            result = await generate_outline(transcript_id, lang, update, context, 0.0)
            update_cost_stats(0, 0, "none", "transcription", assemblyai_duration=0.0)
            logger.info(f"Конспект для {transcript_id}: стоимость аудио уже учтена ранее, увеличен только счётчик запросов.")
        if action == "outline_txt":
            with open(output_path, "w", encoding="utf-8") as f:
                f.write(result)
        elif action == "outline_pdf":
            create_pdf(result, output_path)
        elif action == "outline_docx":
            create_docx(result, output_path)
        await context.bot.send_message(chat_id=query.from_user.id, text=f"✅ Конспект готов! Язык: {lang}")
        with open(output_path, "rb") as doc:
            await context.bot.send_document(chat_id=query.from_user.id, document=doc, filename=f"{filename_prefix}_{lang}{extension}")
    for path in [
        transcript_path + ".txt",
        transcript_path + ".pdf",
        transcript_path + ".docx",
        study_guide_path + ".txt",
        study_guide_path + ".pdf",
        study_guide_path + ".docx",
        outline_path + ".txt",
        outline_path + ".pdf",
        outline_path + ".docx",
    ]:
        if os.path.exists(path):
            os.remove(path)

async def handle_media(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Обработчик медиафайлов (видео, аудио, голосовые сообщения)."""
    message: Optional[Message] = update.message
    if not message:
        logger.error("Сообщение отсутствует в update")
        return

    # Проверяем, что сообщение из приватного чата
    if message.chat.type != "private":
        return

    logger.debug(f"handle_media вызван для сообщения: {message.text or message.caption or 'без текста'}")

    uid = str(uuid.uuid4())
    video_path = os.path.join(TEMP_DIR, f"{uid}_video.mp4")
    audio_path = os.path.join(TEMP_DIR, f"{uid}_audio.mp3")

    try:
        if message.video:
            file = await message.video.get_file()
            if file.file_size is None or file.file_size > 50 * 1024 * 1024:
                await message.reply_text(
                    "🎥 Видео слишком большое (более 50 МБ). Используйте /upload для загрузки через Google Диск.",
                    reply_markup=ReplyKeyboardMarkup([["/upload", "/help"]], resize_keyboard=True)
                )
                return
            
            # Проверяем лимит для алертов
            if file.file_size and check_file_size_limit(file.file_size):
                user_info = f"{message.from_user.username or message.from_user.id}" if message.from_user else "неизвестный пользователь"
                await send_alert_to_subscribers(
                    context.bot, 
                    f"Большой видеофайл: {file.file_size // (1024*1024)} МБ от пользователя {user_info}",
                    "warning"
                )
            
            await message.reply_text("📥 Скачиваю видео...")
            await file.download_to_drive(video_path)
            await message.reply_text("🎧 Извлекаю звук...")
            await extract_audio(video_path, audio_path)

        elif message.audio or message.voice:
            media = message.audio or message.voice
            if not media:
                await message.reply_text("❌ Ошибка: нет аудио или голосового сообщения.", reply_markup=ReplyKeyboardRemove())
                return
            file = await media.get_file()
            if file.file_size is None or file.file_size > 50 * 1024 * 1024:
                await message.reply_text(
                    "📤 Аудиофайл слишком большой (более 50 МБ). Используйте /upload для загрузки через Google Диск.",
                    reply_markup=ReplyKeyboardMarkup([["/upload", "/help"]], resize_keyboard=True)
                )
                return
            
            # Проверяем лимит для алертов
            if file.file_size and check_file_size_limit(file.file_size):
                user_info = f"{message.from_user.username or message.from_user.id}" if message.from_user else "неизвестный пользователь"
                await send_alert_to_subscribers(
                    context.bot, 
                    f"Большой аудиофайл: {file.file_size // (1024*1024)} МБ от пользователя {user_info}",
                    "warning"
                )
            
            await message.reply_text("📥 Скачиваю аудио...")
            await file.download_to_drive(audio_path)

        else:
            await message.reply_text("❌ Отправьте видео, аудио, голос или публичную ссылку.", reply_markup=ReplyKeyboardRemove())
            return

        await message.reply_text("📤 Загружаю файл...")
        url = await upload_audio(audio_path)
        tid = await start_transcription(url)

        await message.reply_text("🧠 Распознаю речь...")
        _, lang, _ = await get_result(tid)
        await show_mode_buttons(message, tid, lang)

    except Exception as e:
        logger.error(f"Ошибка: {str(e)}", exc_info=True)
        
        # Проверяем необходимость отправки алерта об ошибке
        if increment_error_counter():
            user_info = f"{message.from_user.username or message.from_user.id}" if message.from_user else "неизвестный пользователь"
            await send_alert_to_subscribers(
                context.bot,
                f"Критическая ошибка бота: {str(e)}\nПользователь: {user_info}",
                "error"
            )
        
        await message.reply_text(f"❌ Ошибка: {str(e)}", reply_markup=ReplyKeyboardRemove())

    finally:
        for path in [video_path, audio_path]:
            if os.path.exists(path):
                os.remove(path)

async def handle_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Обработчик текстовых сообщений (ссылок)."""
    message: Optional[Message] = update.message
    if not message or not message.text:
        logger.error("Сообщение отсутствует или не содержит текст")
        return
    
    # Проверяем, что сообщение из приватного чата
    if message.chat.type != "private":
        return
    
    logger.debug(f"handle_text вызван для сообщения: {message.text}")

    text = message.text.strip()
    uid = str(uuid.uuid4())
    temp_file = os.path.join(TEMP_DIR, f"{uid}_temp_file")
    audio_path = os.path.join(TEMP_DIR, f"{uid}_audio.mp3")
    transcript_path = os.path.join(TEMP_DIR, f"{uid}_transcript.txt")

    try:
        # Проверка YouTube-ссылки
        if is_youtube_link(text):
            logger.debug(f"Обработка YouTube: {text}")
            await message.reply_text("📥 Скачиваю YouTube видео...")
            cmd = ["yt-dlp", "-x", "--audio-format", "mp3", "-o", audio_path, text]
            proc = await asyncio.create_subprocess_exec(
                *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
            )
            stdout, stderr = await proc.communicate()
            if proc.returncode != 0:
                logger.error(f"yt-dlp ошибка: {stderr.decode()}")
                await message.reply_text("❌ Ошибка скачивания YouTube.")
                return
            await message.reply_text("📤 Загружаю файл...")
            url = await upload_audio(audio_path)
            tid = await start_transcription(url)
            await message.reply_text("🧠 Распознаю речь...")
            _, lang, _ = await get_result(tid)
            await show_mode_buttons(message, tid, lang)
            return

        # Проверка Google Drive
        direct_url = None
        if is_google_drive_link(text):
            await message.reply_text(
                "✅ **Google Drive файл**\n\n"
                "📋 **Поддерживаются:**\n"
                "• Публичные файлы (доступ «Все, у кого есть ссылка»)\n\n"
                "⚠️ **НЕ поддерживаются:**\n"
                "• Приватные файлы\n"
                "• Файлы с ограниченным доступом\n\n"
                "🚀 **Пробуем скачать..."
            )
        
            direct_url = convert_google_drive_link(text)
            if not direct_url:
                await message.reply_text("❌ Неверная ссылка Google Drive.", reply_markup=ReplyKeyboardRemove())
                return
        else:
            await message.reply_text("❌ Отправьте видео, аудио, голосовое сообщение или публичную ссылку на Google Drive или YouTube.", reply_markup=ReplyKeyboardRemove())
            return

        # Проверка доступности ссылки
        if not await check_url_access(direct_url):
            await message.reply_text("❌ Ссылка недоступна.", reply_markup=ReplyKeyboardRemove())
            return

        # Скачивание файла по прямой ссылке
        await message.reply_text("📥 Скачиваю файл по ссылке...")
        await download_file(direct_url, temp_file)

        # Проверка размера файла
        file_size = os.path.getsize(temp_file)
        if file_size > 500 * 1024 * 1024:
            await message.reply_text("❌ Файл слишком большой (более 500 МБ).", reply_markup=ReplyKeyboardRemove())
            return

        # Проверка типа файла (видео или аудио)
        proc = await asyncio.create_subprocess_exec(
            "file", "--mime-type", temp_file,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
        )
        stdout, stderr = await proc.communicate()
        mime = stdout.decode().split(": ")[-1].strip()

       # Дополнительная проверка расширения файла
        file_extension = os.path.splitext(temp_file)[1].lower()
        audio_extensions = ['.mp3', '.wav', '.ogg', '.m4a', '.flac', '.aac']
        video_extensions = ['.mp4', '.avi', '.mov', '.mkv', '.wmv', '.flv', '.webm']
        
        if "video" in mime or file_extension in video_extensions:
            await message.reply_text("🎧 Извлекаю звук...")
            await extract_audio(temp_file, audio_path)
        elif "audio" in mime or file_extension in audio_extensions:
            os.rename(temp_file, audio_path)
        else:
            await message.reply_text(
                f"❌ Неверный тип файла. Поддерживаются только видео и аудио.\n"
                f"�� MIME-тип: {mime}\n"
                f"�� Расширение: {file_extension}",
                reply_markup=ReplyKeyboardRemove()
            )
            return
            

        # Транскрипция
        await message.reply_text("📤 Загружаю файл...")
        url = await upload_audio(audio_path)
        tid = await start_transcription(url)
        await message.reply_text("🧠 Распознаю речь...")
        _, lang, _ = await get_result(tid)
        await show_mode_buttons(message, tid, lang)

    except Exception as e:
        logger.error(f"Ошибка при обработке ссылки: {str(e)}", exc_info=True)
        await message.reply_text(f"❌ Ошибка: {str(e)}", reply_markup=ReplyKeyboardRemove())

    finally:
        for path in [temp_file, audio_path, transcript_path]:
            if os.path.exists(path):
                os.remove(path)

# --- Команды ---

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Обработчик команды /start."""
    if update.message is None:
        logger.error("Update message is None")
        return
    
    # Проверяем, что команда выполняется в приватном чате
    if update.message.chat.type != "private":
        return
    
    # Проверяем, является ли пользователь администратором
    is_user_admin = is_admin(update.message.from_user.id if update.message.from_user else 0)
    
    if is_user_admin:
        welcome_text = (
            "👋 Добро пожаловать, администратор!\n\n"
            "🔧 У вас есть доступ ко всем функциям бота:\n"
            "• Обработка файлов и создание материалов\n"
            "• Мониторинг расходов и статистика\n"
            "• Настройка системы и алертов\n\n"
            "📋 Команды:\n"
            "• /help — справка для пользователей\n"
            "• /admin_help — административная справка\n"
            "• /cost_stats — статистика расходов\n\n"
            "🚀 Отправьте файл или ссылку, чтобы начать!"
        )
    else:
        welcome_text = (
            "👋 Добро пожаловать в DIAlog.ai!\n\n"
            "💡 Я помогу вам:\n"
            "• Создать транскрипцию из аудио/видео\n"
            "• Сгенерировать методичку или конспект\n"
            "• Работать с файлами YouTube и Google Drive\n\n"
            "Если ваш файл больше 50 МБ — используйте /upload для загрузки через Google Диск!\n\n"
            "📋 Команды:\n"
            "• /help — подробная справка\n"
            "• /upload — как отправить большой файл\n"
            "• /model_pro — качество (медленнее)\n"
            "• /model_flash — скорость (экономичнее)\n\n"
            "🚀 Отправьте файл или ссылку, чтобы начать!"
        )
    
    await update.message.reply_text(
        welcome_text,
        reply_markup=ReplyKeyboardMarkup(
            [[KeyboardButton("/help"), KeyboardButton("/upload")]],
            one_time_keyboard=False,
            resize_keyboard=True,
        ),
    )

async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Обработчик команды /help."""
    if update.message is None:
        logger.error("Update message is None")
        return
    
    # Проверяем, что команда выполняется в приватном чате
    if update.message.chat.type != "private":
        return
    
    help_text = (
        "📢 DIAlog.ai — бот для транскрипции и создания учебных материалов!\n\n"
        "💡 Что я умею:\n"
        "- Принимаю видео, аудио, голосовые сообщения (до 50 МБ).\n"
        "- Обрабатываю публичные ссылки YouTube и Google Drive.\n"
        "- Автоматически определяю язык (русский, английский, украинский).\n"
        "- Создаю:\n"
        "  - Транскрипцию (полный текст) в TXT, PDF, DOCX.\n"
        "  - Методичку (структурированное пособие) в TXT, PDF, DOCX.\n"
        "  - Конспект (краткое изложение) в TXT, PDF, DOCX.\n\n"
        "📋 Как использовать:\n"
        "1. Отправьте аудио, видео или ссылку.\n"
        "2. Выберите действие (транскрипция, методичка или конспект) и формат.\n\n"
        "🔗 Публичная ссылка Google Drive или YouTube:\n"
        "1. Откройте файл на Google Drive или YouTube.\n"
        "2. Получите публичную ссылку.\n"
        "3. Отправьте ссылку боту.\n\n"
        "📏 Лимиты по размеру файлов:\n"
        "Тип файла         | Лимит\n"
        "------------------|---------\n"
        "Telegram медиа    | 50 МБ\n"
        "YouTube ссылка    | 1 ГБ\n"
        "Google Drive      | 2 ГБ\n"
        "Прямая ссылка     | 1 ГБ\n\n"
        "Для подробностей используйте /faq.\n\n"
        "🛠 Команды:\n"
        "- /help — справка\n"
        "- /upload — как отправить большой файл\n"
        "- /faq — часто задаваемые вопросы\n"
        "- /model_pro — качество (медленнее)\n"
        "- /model_flash — скорость (экономичнее)\n\n"
        "🚀 Отправьте файл или ссылку, чтобы начать!"
    )
    await update.message.reply_text(
        help_text,
        reply_markup=ReplyKeyboardMarkup(
            [[KeyboardButton("/help"), KeyboardButton("/upload")]],
            one_time_keyboard=False,
            resize_keyboard=True,
        ),
    )

async def status_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Обработчик команды /status."""
    if update.message is None:
        logger.error("Update message is None")
        return
    
    # Проверяем, что команда выполняется в приватном чате
    if update.message.chat.type != "private":
        return
    
    await update.message.reply_text(
        "✅ Бот работает.",
        reply_markup=ReplyKeyboardMarkup(
            [[KeyboardButton("/help"), KeyboardButton("/status")]],
            one_time_keyboard=False,
            resize_keyboard=True,
        ),
    )

async def model_pro_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Переключает на Gemini 2.5 Pro."""
    global CURRENT_MODEL
    if update.message is None:
        return
    
    # Проверяем, что команда выполняется в приватном чате
    if update.message.chat.type != "private":
        return
    
    if initialize_gemini_model("gemini-2.5-pro"):
        CURRENT_MODEL = "gemini-2.5-pro"
        await update.message.reply_text(
            "✅ Переключено на Gemini 2.5 Pro (максимальное качество)",
            reply_markup=ReplyKeyboardMarkup(
                [[KeyboardButton("/help"), KeyboardButton("/status")]],
                one_time_keyboard=False,
                resize_keyboard=True,
            ),
        )
    else:
        await update.message.reply_text(
            "❌ Не удалось переключиться на Gemini 2.5 Pro",
            reply_markup=ReplyKeyboardMarkup(
                [[KeyboardButton("/help"), KeyboardButton("/status")]],
                one_time_keyboard=False,
                resize_keyboard=True,
            ),
        )

async def model_flash_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Переключает на Gemini 2.5 Flash."""
    global CURRENT_MODEL
    if update.message is None:
        return
    
    # Проверяем, что команда выполняется в приватном чате
    if update.message.chat.type != "private":
        return
    
    if initialize_gemini_model("gemini-2.5-flash"):
        CURRENT_MODEL = "gemini-2.5-flash"
        await update.message.reply_text(
            "✅ Переключено на Gemini 2.5 Flash (быстрая генерация)",
            reply_markup=ReplyKeyboardMarkup(
                [[KeyboardButton("/help"), KeyboardButton("/status")]],
                one_time_keyboard=False,
                resize_keyboard=True,
            ),
        )
    else:
        await update.message.reply_text(
            "❌ Не удалось переключиться на Gemini 2.5 Flash",
            reply_markup=ReplyKeyboardMarkup(
                [[KeyboardButton("/help"), KeyboardButton("/status")]],
                one_time_keyboard=False,
                resize_keyboard=True,
            ),
        )

async def model_status_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Показывает текущую модель."""
    if update.message is None:
        return
    
    # Проверяем, что команда выполняется в приватном чате
    if update.message.chat.type != "private":
        return
    
    model_info = {
        "gemini-2.5-pro": "Gemini 2.5 Pro - максимальное качество, медленнее",
        "gemini-2.5-flash": "Gemini 2.5 Flash - быстро, экономично"
    }
    
    status_text = f"🤖 Текущая модель: {CURRENT_MODEL}\n"
    status_text += f"📝 Описание: {model_info.get(CURRENT_MODEL, 'Неизвестная модель')}\n\n"
    status_text += "🔄 Команды для переключения:\n"
    status_text += "/model_pro - переключиться на Pro\n"
    status_text += "/model_flash - переключиться на Flash"
    
    await update.message.reply_text(
        status_text,
        reply_markup=ReplyKeyboardMarkup(
            [[KeyboardButton("/help"), KeyboardButton("/status")]],
            one_time_keyboard=False,
            resize_keyboard=True,
        ),
    )

async def cost_stats_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if update.message is None:
        return
    if update.message.chat.type != "private":
        return
    if ALERTS_CONFIG["admin_chat_id"] and (not update.message.from_user or update.message.from_user.id != ALERTS_CONFIG["admin_chat_id"]):
        await update.message.reply_text(
            "❌ Эта команда доступна только администратору.",
            reply_markup=ReplyKeyboardMarkup(
                [[KeyboardButton("/help"), KeyboardButton("/status")]],
                one_time_keyboard=False,
                resize_keyboard=True,
            ),
        )
        return
    stats = load_cost_stats()
    args = context.args if hasattr(context, 'args') else []
    period = None
    if args:
        if args[0].lower() == "week":
            period = 7
        elif args[0].lower() == "month":
            period = 30
    if period:
        # Суммируем usage и стоимость за период
        cutoff = (datetime.now() - timedelta(days=period-1)).strftime("%Y-%m-%d")
        total_cost = 0.0
        total_requests = 0
        model_usage = {}
        for date, daily in stats.get('daily_stats', {}).items():
            if date >= cutoff:
                total_cost += daily.get('cost', 0)
                total_requests += daily.get('requests', 0)
                for t, c in daily.get('types', {}).items():
                    model_usage[t] = model_usage.get(t, 0) + c
        report = "💰 СТАТИСТИКА РАСХОДОВ\n\n"
        report += f"📊 Общая статистика:\n  Всего запросов: {total_requests}\n  Общая стоимость: ${total_cost:.4f}\n\n"
        if model_usage:
            report += f"🤖 Использование моделей:\n"
            for model_name, usage in model_usage.items():
                if model_name == "assemblyai":
                    report += f"  🎤 AssemblyAI: {usage['requests']} запросов, ${usage['total_cost']:.4f} ({usage['total_hours']:.2f} часов)\n"
                else:
                    model_display = "Pro" if "pro" in model_name else "Flash"
                    report += f"  {model_display}: {usage['requests']} запросов, ${usage['total_cost']:.4f}"
                    if 'input_tokens' in usage and 'output_tokens' in usage:
                        report += f" (input: {usage['input_tokens']}, output: {usage['output_tokens']})\n"
        await update.message.reply_text(report.strip(), reply_markup=ReplyKeyboardMarkup(
            [[KeyboardButton("/help"), KeyboardButton("/status")]],
            one_time_keyboard=False,
            resize_keyboard=True,
        ))
        return
    # ... существующий код для обычного отчёта ...

async def subscribe_alerts_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Подписка на алерты мониторинга."""
    if update.message is None:
        return
    
    # Проверяем, что команда выполняется в приватном чате
    if update.message.chat.type != "private":
        return
    
    # Проверяем, является ли пользователь администратором
    if ALERTS_CONFIG["admin_chat_id"] and (not update.message.from_user or update.message.from_user.id != ALERTS_CONFIG["admin_chat_id"]):
        await update.message.reply_text(
            "❌ Эта команда доступна только администратору.",
            reply_markup=ReplyKeyboardMarkup(
                [[KeyboardButton("/help"), KeyboardButton("/status")]],
                one_time_keyboard=False,
                resize_keyboard=True,
            ),
        )
        return
    
    chat_id = update.message.chat.id
    username = update.message.from_user.username if update.message.from_user else None
    
    success, message = add_alert_subscriber(chat_id, username)
    
    await update.message.reply_text(
        f"{'✅' if success else 'ℹ️'} {message}\n\n"
        f"📋 Вы будете получать уведомления о:\n"
        f"• Превышении дневного лимита расходов (>${ALERTS_CONFIG['daily_cost_limit']})\n"
        f"• Ошибках API и сбоях\n"
        f"• Больших файлах (>{ALERTS_CONFIG['file_size_limit'] // (1024*1024)} МБ)\n"
        f"• Важных событиях бота\n\n"
        f"🔧 Команды:\n"
        f"• /unsubscribe_alerts - отписаться\n"
        f"• /alerts_status - статус подписки",
        reply_markup=ReplyKeyboardMarkup(
            [[KeyboardButton("/help"), KeyboardButton("/status")]],
            one_time_keyboard=False,
            resize_keyboard=True,
        ),
    )

async def unsubscribe_alerts_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Отписка от алертов мониторинга."""
    if update.message is None:
        return
    
    # Проверяем, что команда выполняется в приватном чате
    if update.message.chat.type != "private":
        return
    
    # Проверяем, является ли пользователь администратором
    if ALERTS_CONFIG["admin_chat_id"] and (not update.message.from_user or update.message.from_user.id != ALERTS_CONFIG["admin_chat_id"]):
        await update.message.reply_text(
            "❌ Эта команда доступна только администратору.",
            reply_markup=ReplyKeyboardMarkup(
                [[KeyboardButton("/help"), KeyboardButton("/status")]],
                one_time_keyboard=False,
                resize_keyboard=True,
            ),
        )
        return
    
    chat_id = update.message.chat.id
    success, message = remove_alert_subscriber(chat_id)
    
    await update.message.reply_text(
        f"{'✅' if success else 'ℹ️'} {message}",
        reply_markup=ReplyKeyboardMarkup(
            [[KeyboardButton("/help"), KeyboardButton("/status")]],
            one_time_keyboard=False,
            resize_keyboard=True,
        ),
    )

async def alerts_status_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Показывает статус подписки на алерты."""
    if update.message is None:
        return
    
    # Проверяем, что команда выполняется в приватном чате
    if update.message.chat.type != "private":
        return
    
    # Проверяем, является ли пользователь администратором
    if ALERTS_CONFIG["admin_chat_id"] and (not update.message.from_user or update.message.from_user.id != ALERTS_CONFIG["admin_chat_id"]):
        await update.message.reply_text(
            "❌ Эта команда доступна только администратору.",
            reply_markup=ReplyKeyboardMarkup(
                [[KeyboardButton("/help"), KeyboardButton("/status")]],
                one_time_keyboard=False,
                resize_keyboard=True,
            ),
        )
        return
    
    chat_id = update.message.chat.id
    subscribers_data = load_alerts_subscribers()
    
    # Проверяем, подписан ли пользователь
    is_subscribed = any(sub["chat_id"] == chat_id for sub in subscribers_data["subscribers"])
    
    if is_subscribed:
        # Находим информацию о подписке
        subscriber_info = next(sub for sub in subscribers_data["subscribers"] if sub["chat_id"] == chat_id)
        subscribed_at = datetime.fromisoformat(subscriber_info["subscribed_at"])
        
        status_text = (
            f"✅ **Вы подписаны на алерты**\n\n"
            f"📅 Дата подписки: {subscribed_at.strftime('%d.%m.%Y %H:%M')}\n"
            f"👤 Всего подписчиков: {len(subscribers_data['subscribers'])}\n\n"
            f"🔔 Вы получаете уведомления о:\n"
            f"• Расходах >${ALERTS_CONFIG['daily_cost_limit']}/день\n"
            f"• Ошибках API\n"
            f"• Файлах >{ALERTS_CONFIG['file_size_limit'] // (1024*1024)} МБ\n"
            f"• Важных событиях\n\n"
            f"🔧 /unsubscribe_alerts - отписаться"
        )
    else:
        status_text = (
            f"ℹ️ **Вы не подписаны на алерты**\n\n"
            f"📋 Подписка позволяет получать уведомления о:\n"
            f"• Превышении лимитов расходов\n"
            f"• Ошибках и сбоях\n"
            f"• Важных событиях бота\n\n"
            f"🔧 /subscribe_alerts - подписаться"
        )
    
    await update.message.reply_text(
        status_text,
        reply_markup=ReplyKeyboardMarkup(
            [[KeyboardButton("/help"), KeyboardButton("/status")]],
            one_time_keyboard=False,
            resize_keyboard=True,
        ),
    )

async def setup_monitoring_channel_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Настройка канала мониторинга (только для администратора)."""
    if update.message is None:
        return
    
    # Проверяем, является ли пользователь администратором
    if ALERTS_CONFIG["admin_chat_id"] and (not update.message.from_user or update.message.from_user.id != ALERTS_CONFIG["admin_chat_id"]):
        await update.message.reply_text(
            "❌ Эта команда доступна только администратору.",
            reply_markup=ReplyKeyboardMarkup(
                [[KeyboardButton("/help"), KeyboardButton("/status")]],
                one_time_keyboard=False,
                resize_keyboard=True,
            ),
        )
        return
    
    # Получаем ID текущего чата
    chat_id = update.message.chat.id
    chat_type = update.message.chat.type
    
    if chat_type == "private":
        await update.message.reply_text(
            "❌ Эта команда должна быть выполнена в канале или группе.\n\n"
            "📋 Инструкция:\n"
            "1. Добавьте бота в канал/группу как администратора\n"
            "2. Выполните команду /setup_monitoring_channel в этом канале/группе\n"
            "3. Бот автоматически настроит канал для мониторинга",
            reply_markup=ReplyKeyboardMarkup(
                [[KeyboardButton("/help"), KeyboardButton("/status")]],
                one_time_keyboard=False,
                resize_keyboard=True,
            ),
        )
        return
    
    # Сохраняем ID канала
    ALERTS_CONFIG["monitoring_channel_id"] = chat_id
    save_alerts_config()  # Сохраняем настройки в файл
    
    # Отправляем тестовое сообщение
    try:
        await context.bot.send_message(
            chat_id=chat_id,
            text="✅ **Канал мониторинга настроен!**\n\n"
                 "🔔 Сюда будут приходить все алерты:\n"
                 "• Превышение лимитов расходов\n"
                 "• Ошибки API\n"
                 "• Большие файлы\n"
                 "• Ежедневные отчеты\n\n"
                 "📊 Статистика будет обновляться автоматически",
            parse_mode='Markdown'
        )
        
        await update.message.reply_text(
            f"✅ Канал мониторинга успешно настроен!\n"
            f"📋 ID канала: {chat_id}\n"
            f"🔔 Все алерты теперь будут отправляться сюда.\n"
            f"💾 Настройки сохранены в файл.",
            reply_markup=ReplyKeyboardMarkup(
                [[KeyboardButton("/help"), KeyboardButton("/status")]],
                one_time_keyboard=False,
                resize_keyboard=True,
            ),
        )
        
    except Exception as e:
        await update.message.reply_text(
            f"❌ Ошибка настройки канала: {str(e)}\n\n"
            f"Убедитесь, что бот является администратором канала.",
            reply_markup=ReplyKeyboardMarkup(
                [[KeyboardButton("/help"), KeyboardButton("/status")]],
                one_time_keyboard=False,
                resize_keyboard=True,
            ),
        )

async def daily_report_time_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Показывает и позволяет изменить время отправки ежедневного отчета."""
    if update.message is None:
        return
    
    # Проверяем, что команда выполняется в приватном чате
    if update.message.chat.type != "private":
        return
    
    # Проверяем, является ли пользователь администратором
    if ALERTS_CONFIG["admin_chat_id"] and (not update.message.from_user or update.message.from_user.id != ALERTS_CONFIG["admin_chat_id"]):
        await update.message.reply_text(
            "❌ Эта команда доступна только администратору.",
            reply_markup=ReplyKeyboardMarkup(
                [[KeyboardButton("/help"), KeyboardButton("/status")]],
                one_time_keyboard=False,
                resize_keyboard=True,
            ),
        )
        return
    
    current_hour = ALERTS_CONFIG["daily_report_hour"]
    current_minute = ALERTS_CONFIG["daily_report_minute"]
    
    status_text = (
        f"📊 **Время отправки ежедневного отчета**\n\n"
        f"🕐 Текущее время: {current_hour:02d}:{current_minute:02d}\n\n"
        f"📋 Для изменения времени используйте:\n"
        f"`/daily_report_time HH:MM`\n\n"
        f"Примеры:\n"
        f"• `/daily_report_time 23:00` - в 23:00\n"
        f"• `/daily_report_time 09:30` - в 9:30 утра\n"
        f"• `/daily_report_time 18:00` - в 18:00\n\n"
        f"💡 Рекомендуется время после рабочего дня"
    )
    
    await update.message.reply_text(
        status_text,
        parse_mode='Markdown',
        reply_markup=ReplyKeyboardMarkup(
            [[KeyboardButton("/help"), KeyboardButton("/status")]],
            one_time_keyboard=False,
            resize_keyboard=True,
        ),
    )

async def set_daily_report_time_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Устанавливает время отправки ежедневного отчета."""
    if update.message is None:
        return
    
    # Проверяем, что команда выполняется в приватном чате
    if update.message.chat.type != "private":
        return
    
    # Проверяем, является ли пользователь администратором
    if ALERTS_CONFIG["admin_chat_id"] and (not update.message.from_user or update.message.from_user.id != ALERTS_CONFIG["admin_chat_id"]):
        await update.message.reply_text(
            "❌ Эта команда доступна только администратору.",
            reply_markup=ReplyKeyboardMarkup(
                [[KeyboardButton("/help"), KeyboardButton("/status")]],
                one_time_keyboard=False,
                resize_keyboard=True,
            ),
        )
        return
    
    # Проверяем аргументы команды
    if not context.args or len(context.args) != 1:
        await update.message.reply_text(
            "❌ Неверный формат команды.\n\n"
            "Использование: `/daily_report_time HH:MM`\n"
            "Пример: `/daily_report_time 23:00`",
            parse_mode='Markdown',
            reply_markup=ReplyKeyboardMarkup(
                [[KeyboardButton("/help"), KeyboardButton("/status")]],
                one_time_keyboard=False,
                resize_keyboard=True,
            ),
        )
        return
    
    time_str = context.args[0]
    
    # Парсим время
    try:
        if ':' not in time_str:
            raise ValueError("Неверный формат времени")
        
        hour_str, minute_str = time_str.split(':')
        hour = int(hour_str)
        minute = int(minute_str)
        
        if not (0 <= hour <= 23 and 0 <= minute <= 59):
            raise ValueError("Время вне допустимого диапазона")
        
    except ValueError as e:
        await update.message.reply_text(
            f"❌ Ошибка парсинга времени: {str(e)}\n\n"
            f"Используйте формат: HH:MM\n"
            f"Пример: 23:00, 09:30, 18:00",
            reply_markup=ReplyKeyboardMarkup(
                [[KeyboardButton("/help"), KeyboardButton("/status")]],
                one_time_keyboard=False,
                resize_keyboard=True,
            ),
        )
        return
    
    # Обновляем настройки
    old_time = f"{ALERTS_CONFIG['daily_report_hour']:02d}:{ALERTS_CONFIG['daily_report_minute']:02d}"
    ALERTS_CONFIG["daily_report_hour"] = hour
    ALERTS_CONFIG["daily_report_minute"] = minute
    new_time = f"{hour:02d}:{minute:02d}"
    
    # Сохраняем настройки в файл
    save_alerts_config()
    
    await update.message.reply_text(
        f"✅ **Время ежедневного отчета изменено**\n\n"
        f"🕐 Было: {old_time}\n"
        f"🕐 Стало: {new_time}\n\n"
        f"📊 Отчет будет отправляться каждый день в {new_time}\n"
        f"💾 Настройки сохранены в файл",
        parse_mode='Markdown',
        reply_markup=ReplyKeyboardMarkup(
            [[KeyboardButton("/help"), KeyboardButton("/status")]],
            one_time_keyboard=False,
            resize_keyboard=True,
        ),
    )
    
    logger.info(f"Время ежедневного отчета изменено: {old_time} → {new_time}")

def create_pdf(text: str, output_path: str):
    """Сохраняет текст в PDF-файл с поддержкой кириллицы и форматирования."""
    # Регистрируем шрифт для кириллицы
    try:
        font_path = os.path.join(os.path.dirname(__file__), "fonts", "DejaVuSans.ttf")
        if os.path.exists(font_path):
            pdfmetrics.registerFont(TTFont('DejaVuSans', font_path))
            default_font = 'DejaVuSans'
        else:
            default_font = 'Helvetica'
            logger.warning("Шрифт DejaVuSans.ttf не найден, используем Helvetica")
    except Exception as e:
        logger.warning(f"Ошибка загрузки шрифта: {e}")
        default_font = 'Helvetica'
    
    doc = SimpleDocTemplate(output_path, pagesize=A4, 
                          leftMargin=1*inch, rightMargin=1*inch,
                          topMargin=1*inch, bottomMargin=1*inch)
    
    styles = getSampleStyleSheet()
    
    # Настраиваем стили
    normal_style = styles['Normal']
    normal_style.fontName = default_font
    normal_style.fontSize = 11
    normal_style.leading = 14
    normal_style.textColor = black
    
    title_style = styles['Heading1']
    title_style.fontName = default_font
    title_style.fontSize = 16
    title_style.leading = 20
    title_style.textColor = darkblue
    title_style.spaceAfter = 12
    title_style.alignment = TA_CENTER  # Центрируем заголовки
    
    subtitle_style = styles['Heading2']
    subtitle_style.fontName = default_font
    subtitle_style.fontSize = 14
    subtitle_style.leading = 18
    subtitle_style.textColor = darkblue
    subtitle_style.spaceAfter = 8
    subtitle_style.alignment = TA_CENTER  # Центрируем подзаголовки
    
    story = []
    lines = text.split('\n')
    
    for line in lines:
        line = line.strip()
        if not line:
            story.append(Spacer(1, 6))
        elif line.isupper() and len(line) > 3 and not line.startswith('•'):
            # Заголовок с отступом сверху и снизу
            story.append(Spacer(1, 18))  # Отступ сверху
            story.append(Paragraph(line, title_style))
            story.append(Spacer(1, 12))  # Отступ снизу
        elif any(keyword in line.upper() for keyword in ['ТЕМА', 'РЕЗЮМЕ', 'ВОПРОСЫ', 'ИСТОЧНИКИ', 'ПРИМЕНЕНИЕ']):
            # Подзаголовок с отступом сверху и снизу
            story.append(Spacer(1, 14))  # Отступ сверху
            story.append(Paragraph(line, subtitle_style))
            story.append(Spacer(1, 8))   # Отступ снизу
        elif line.startswith('    '):
            story.append(Paragraph(line, normal_style))
        else:
            story.append(Paragraph(line, normal_style))
    doc.build(story)

def create_docx(text: str, output_path: str):
    """Сохраняет текст в DOCX-файл с красивым форматированием."""
    from docx.shared import Inches, Pt, RGBColor
    from docx.enum.text import WD_ALIGN_PARAGRAPH
    
    doc = Document()
    
    lines = text.split('\n')
    
    for line in lines:
        line = line.strip()
        if not line:
            doc.add_paragraph()
            continue
            
        # Очищаем от лишних символов
        clean_line = line
        clean_line = re.sub(r'^\*+\s*', '', clean_line)  # Убираем * в начале
        clean_line = re.sub(r'\*+$', '', clean_line)     # Убираем * в конце
        clean_line = re.sub(r'\s+', ' ', clean_line)     # Убираем лишние пробелы
        
        if not clean_line:
            continue
            
        # Определяем тип строки
        if clean_line.isupper() and len(clean_line) > 3 and not clean_line.startswith('•'):
            # Главный заголовок
            doc.add_paragraph()  # Отступ сверху
            p = doc.add_paragraph()
            run = p.add_run(clean_line)
            run.font.name = 'Arial'
            run.font.size = Pt(16)
            run.font.bold = True
            run.font.color.rgb = RGBColor(0, 0, 139)  # Темно-синий
            p.alignment = WD_ALIGN_PARAGRAPH.CENTER
            doc.add_paragraph()  # Отступ снизу
            
        elif any(keyword in clean_line.upper() for keyword in ['ТЕМА', 'РЕЗЮМЕ', 'ВОПРОСЫ', 'ИСТОЧНИКИ', 'ПРИМЕНЕНИЕ']):
            # Подзаголовок
            doc.add_paragraph()  # Отступ сверху
            p = doc.add_paragraph()
            run = p.add_run(clean_line)
            run.font.name = 'Arial'
            run.font.size = Pt(14)
            run.font.bold = True
            run.font.color.rgb = RGBColor(0, 0, 139)  # Темно-синий
            p.alignment = WD_ALIGN_PARAGRAPH.CENTER
            doc.add_paragraph()  # Отступ снизу
            
        elif clean_line.startswith('    ') or clean_line.startswith('•'):
            # Список с отступом
            p = doc.add_paragraph()
            p.paragraph_format.left_indent = Inches(0.3)
            run = p.add_run(clean_line.lstrip())
            run.font.name = 'Arial'
            run.font.size = Pt(11)
            p.alignment = WD_ALIGN_PARAGRAPH.LEFT
        elif re.match(r'^\d+\.', clean_line):
            # Нумерованный список
            p = doc.add_paragraph()
            p.paragraph_format.left_indent = Inches(0.3)
            run = p.add_run(clean_line)
            run.font.name = 'Arial'
            run.font.size = Pt(11)
            p.alignment = WD_ALIGN_PARAGRAPH.LEFT
        else:
            # Обычный текст
            p = doc.add_paragraph()
            run = p.add_run(clean_line)
            run.font.name = 'Arial'
            run.font.size = Pt(11)
            p.alignment = WD_ALIGN_PARAGRAPH.LEFT
    
    doc.save(output_path)

def load_alerts_subscribers():
    """Загружает список подписчиков на алерты."""
    try:
        if os.path.exists(ALERTS_SUBSCRIBERS_FILE):
            with open(ALERTS_SUBSCRIBERS_FILE, 'r', encoding='utf-8') as f:
                return json.load(f)
    except Exception as e:
        logger.warning(f"Ошибка загрузки подписчиков на алерты: {e}")
    return {"subscribers": [], "admin": None}

def save_alerts_subscribers(subscribers_data):
    """Сохраняет список подписчиков на алерты."""
    try:
        with open(ALERTS_SUBSCRIBERS_FILE, 'w', encoding='utf-8') as f:
            json.dump(subscribers_data, f, indent=2, ensure_ascii=False)
    except Exception as e:
        logger.warning(f"Ошибка сохранения подписчиков на алерты: {e}")

def add_alert_subscriber(chat_id: int, username: Optional[str] = None):
    """Добавляет подписчика на алерты."""
    subscribers_data = load_alerts_subscribers()
    subscriber_info = {
        "chat_id": chat_id,
        "username": username,
        "subscribed_at": datetime.now().isoformat()
    }
    
    # Проверяем, не подписан ли уже
    for sub in subscribers_data["subscribers"]:
        if sub["chat_id"] == chat_id:
            return False, "Вы уже подписаны на алерты"
    
    subscribers_data["subscribers"].append(subscriber_info)
    save_alerts_subscribers(subscribers_data)
    logger.info(f"Новый подписчик на алерты: {chat_id} ({username})")
    return True, "Вы успешно подписались на алерты"

def remove_alert_subscriber(chat_id: int):
    """Удаляет подписчика из алертов."""
    subscribers_data = load_alerts_subscribers()
    original_count = len(subscribers_data["subscribers"])
    
    subscribers_data["subscribers"] = [
        sub for sub in subscribers_data["subscribers"] 
        if sub["chat_id"] != chat_id
    ]
    
    if len(subscribers_data["subscribers"]) < original_count:
        save_alerts_subscribers(subscribers_data)
        logger.info(f"Подписчик удален из алертов: {chat_id}")
        return True, "Вы отписались от алертов"
    
    return False, "Вы не были подписаны на алерты"

async def send_alert_to_subscribers(bot, message: str, alert_type: str = "info"):
    """Отправляет алерты в канал мониторинга и подписчикам."""
    subscribers = set()
    # Основной канал мониторинга
    if ALERTS_CONFIG.get("monitoring_channel_id"):
        subscribers.add(ALERTS_CONFIG["monitoring_channel_id"])
    # Можно добавить личный ID админа, если нужно дублировать алерты лично:
    # subscribers.add(ALERTS_CONFIG["admin_chat_id"])
    # Добавить других подписчиков из файла, если реализовано
    try:
        data = load_alerts_subscribers()
        for chat_id in data.get("subscribers", []):
            subscribers.add(chat_id)
    except Exception:
        pass
    for chat_id in subscribers:
        try:
            await bot.send_message(chat_id=chat_id, text=message)
        except Exception as e:
            logger.warning(f"Не удалось отправить алерт в {chat_id}: {e}")

def check_daily_cost_limit():
    """Проверяет превышение дневного лимита расходов."""
    stats = load_cost_stats()
    today = datetime.now().strftime("%Y-%m-%d")
    
    if today in stats["daily_stats"]:
        daily_cost = stats["daily_stats"][today]["cost"]
        if daily_cost > ALERTS_CONFIG["daily_cost_limit"]:
            return True, daily_cost
    
    return False, 0.0

def check_file_size_limit(file_size: int):
    """Проверяет превышение лимита размера файла."""
    return file_size > ALERTS_CONFIG["file_size_limit"]

def increment_error_counter():
    """Увеличивает счетчик ошибок и проверяет необходимость алерта."""
    global error_counter, last_error_time
    
    current_time = datetime.now()
    
    # Сбрасываем счетчик если прошло больше часа
    if last_error_time and (current_time - last_error_time).total_seconds() > 3600:
        error_counter = 0
    
    error_counter += 1
    last_error_time = current_time
    
    return error_counter >= ALERTS_CONFIG["error_threshold"]

async def send_daily_report(bot):
    """Отправляет ежедневный отчет всем подписчикам."""
    stats = load_cost_stats()
    today = datetime.now().strftime("%Y-%m-%d")
    
    if today not in stats["daily_stats"]:
        return  # Нет данных за сегодня
    
    today_stats = stats["daily_stats"][today]
    
    report = f"📊 **Ежедневный отчет ({today})**\n\n"
    report += f"💰 Расходы: ${today_stats['cost']:.4f}\n"
    report += f"📝 Запросов: {today_stats['requests']}\n"
    
    if today_stats['types']:
        report += f"📋 Типы запросов:\n"
        for req_type, count in today_stats['types'].items():
            type_display = {"study_guide": "Методички", "outline": "Конспекты"}.get(req_type, req_type)
            report += f"  • {type_display}: {count}\n"
    
    # Проверяем превышение лимита
    if today_stats['cost'] > ALERTS_CONFIG['daily_cost_limit']:
        report += f"\n⚠️ **ПРЕВЫШЕН ДНЕВНОЙ ЛИМИТ!**\n"
        report += f"Лимит: ${ALERTS_CONFIG['daily_cost_limit']}\n"
        report += f"Факт: ${today_stats['cost']:.2f}\n"
        report += f"Превышение: ${today_stats['cost'] - ALERTS_CONFIG['daily_cost_limit']:.2f}"
    
    await send_alert_to_subscribers(bot, report, "info")

async def check_and_send_cost_alerts(bot):
    """Проверяет превышение лимитов и отправляет алерты."""
    exceeded, daily_cost = check_daily_cost_limit()
    if exceeded:
        alert_message = (
            f"💰 **ПРЕВЫШЕН ДНЕВНОЙ ЛИМИТ РАСХОДОВ!**\n\n"
            f"📊 Сегодня: ${daily_cost:.2f}\n"
            f"🚫 Лимит: ${ALERTS_CONFIG['daily_cost_limit']}\n"
            f"⚠️ Превышение: ${daily_cost - ALERTS_CONFIG['daily_cost_limit']:.2f}\n\n"
            f"💡 Рекомендации:\n"
            f"• Переключитесь на Flash модель (/model_flash)\n"
            f"• Ограничьте количество запросов\n"
            f"• Проверьте статистику (/cost_stats)"
        )
        await send_alert_to_subscribers(bot, alert_message, "cost")

def count_tokens_accurate(text: str) -> int:
    """Точный подсчет токенов для Gemini с использованием tiktoken."""
    try:
        import tiktoken
        # Используем cl100k_base для GPT-4/Gemini моделей
        encoding = tiktoken.get_encoding("cl100k_base")
        return len(encoding.encode(text))
    except ImportError:
        logger.warning("tiktoken не установлен. Используется улучшенная оценка.")
        # Улучшенная оценка: учитываем знаки препинания и специальные символы
        words = len(text.split())
        chars = len(text)
        estimated_tokens = int(words * 1.3 + chars * 0.1)
        return estimated_tokens
    except Exception as e:
        logger.warning(f"Ошибка точного подсчета токенов: {e}")
        # Fallback: улучшенная оценка
        words = len(text.split())
        chars = len(text)
        estimated_tokens = int(words * 1.3 + chars * 0.1)
        return estimated_tokens

async def admin_help_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Показывает административную справку."""
    if update.message is None:
        return
    
    # Проверяем, что команда выполняется в приватном чате
    if update.message.chat.type != "private":
        return
    
    # Проверяем, является ли пользователь администратором
    if not is_admin(update.message.from_user.id if update.message.from_user else 0):
        await update.message.reply_text(
            "❌ Эта команда доступна только администратору.",
            reply_markup=ReplyKeyboardMarkup(
                [[KeyboardButton("/help"), KeyboardButton("/status")]],
                one_time_keyboard=False,
                resize_keyboard=True,
            ),
        )
        return
    
    admin_help_text = (
        "🔧 АДМИНИСТРАТИВНАЯ СПРАВКА\n\n"
        "Мониторинг и статистика:\n"
        "- /cost_stats — статистика расходов\n"
        "- /send_stats_to_channel — отправить статистику в канал\n"
        "- /subscribe_alerts — подписаться на алерты\n"
        "- /unsubscribe_alerts — отписаться от алертов\n"
        "- /alerts_status — статус подписки на алерты\n"
        "- /monitoring_status — статус настроек мониторинга\n\n"
        "Настройка системы:\n"
        "- /setup_monitoring_channel — настроить канал мониторинга\n"
        "- /daily_report_time — время отправки ежедневного отчета\n"
        "- /set_daily_report_time HH:MM — изменить время отчета\n\n"
        "Обычные команды:\n"
        "- /help — справка для пользователей\n"
        "- /status — статус бота\n"
        "- /model_pro — переключиться на Pro\n"
        "- /model_flash — переключиться на Flash\n"
        "- /model_status — текущая модель\n\n"
        "Полезные команды:\n"
        "- /admin_help — эта справка\n\n"
        "Алерты отправляются автоматически:\n"
        "• При превышении дневного лимита расходов\n"
        "• При ошибках API\n"
        "• При больших файлах\n"
        "• Ежедневные отчеты в заданное время"
    )
    
    await update.message.reply_text(
        admin_help_text,
        reply_markup=ReplyKeyboardMarkup(
            [[KeyboardButton("/help"), KeyboardButton("/status")]],
            one_time_keyboard=False,
            resize_keyboard=True,
        ),
    )

async def monitoring_status_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Показывает статус настроек мониторинга."""
    if update.message is None:
        return
    
    # Проверяем, что команда выполняется в приватном чате
    if update.message.chat.type != "private":
        return
    
    # Проверяем, является ли пользователь администратором
    if not is_admin(update.message.from_user.id if update.message.from_user else 0):
        await update.message.reply_text(
            "❌ Эта команда доступна только администратору.",
            reply_markup=ReplyKeyboardMarkup(
                [[KeyboardButton("/help"), KeyboardButton("/status")]],
                one_time_keyboard=False,
                resize_keyboard=True,
            ),
        )
        return
    
    # Загружаем актуальные настройки
    load_alerts_config()
    
    # Проверяем подписчиков
    subscribers_data = load_alerts_subscribers()
    subscribers_count = len(subscribers_data["subscribers"])
    
    # Статус канала мониторинга
    channel_status = "✅ Настроен" if ALERTS_CONFIG["monitoring_channel_id"] else "❌ Не настроен"
    channel_id = ALERTS_CONFIG["monitoring_channel_id"] or "Не задан"
    
    # Время ежедневного отчета
    report_time = f"{ALERTS_CONFIG['daily_report_hour']:02d}:{ALERTS_CONFIG['daily_report_minute']:02d}"
    
    status_text = (
        f"📊 СТАТУС МОНИТОРИНГА\n\n"
        f"🔔 Канал мониторинга:\n"
        f"• Статус: {channel_status}\n"
        f"• ID канала: {channel_id}\n\n"
        f"👥 Подписчики на алерты:\n"
        f"• Количество: {subscribers_count}\n\n"
        f"📅 Ежедневный отчет:\n"
        f"• Время: {report_time}\n"
        f"• Лимит расходов: ${ALERTS_CONFIG['daily_cost_limit']}\n\n"
        f"⚙️ Другие настройки:\n"
        f"• Лимит файла: {ALERTS_CONFIG['file_size_limit'] // (1024*1024)} МБ\n"
        f"• Порог ошибок: {ALERTS_CONFIG['error_threshold']}\n\n"
        f"💡 Рекомендации:\n"
    )
    
    if not ALERTS_CONFIG["monitoring_channel_id"]:
        status_text += "• Выполните /setup_monitoring_channel в канале\n"
    
    if subscribers_count == 0:
        status_text += "• Выполните /subscribe_alerts для получения уведомлений\n"
    
    status_text += "• Используйте /cost_stats для проверки статистики\n"
    status_text += "• Используйте /send_stats_to_channel для отправки в канал"
    
    await update.message.reply_text(
        status_text,
        reply_markup=ReplyKeyboardMarkup(
            [[KeyboardButton("/help"), KeyboardButton("/status")]],
            one_time_keyboard=False,
            resize_keyboard=True,
        ),
    )

async def send_stats_to_channel_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Отправляет статистику расходов в канал мониторинга."""
    if update.message is None:
        return
    
    # Проверяем, что команда выполняется в приватном чате
    if update.message.chat.type != "private":
        return
    
    # Проверяем, является ли пользователь администратором
    if not is_admin(update.message.from_user.id if update.message.from_user else 0):
        await update.message.reply_text(
            "❌ Эта команда доступна только администратору.",
            reply_markup=ReplyKeyboardMarkup(
                [[KeyboardButton("/help"), KeyboardButton("/status")]],
                one_time_keyboard=False,
                resize_keyboard=True,
            ),
        )
        return
    
    # Проверяем, настроен ли канал мониторинга
    if not ALERTS_CONFIG["monitoring_channel_id"]:
        await update.message.reply_text(
            "❌ Канал мониторинга не настроен.\n\n"
            "Выполните /setup_monitoring_channel в канале для настройки.",
            reply_markup=ReplyKeyboardMarkup(
                [[KeyboardButton("/help"), KeyboardButton("/status")]],
                one_time_keyboard=False,
                resize_keyboard=True,
            ),
        )
        return
    
    # Загружаем статистику
    stats = load_cost_stats()
    
    # Формируем отчет для канала
    report = "📊 **СТАТИСТИКА РАСХОДОВ**\n\n"
    report += f"💰 **Общая статистика:**\n"
    report += f"• Всего запросов: {stats['total_requests']}\n"
    report += f"• Общая стоимость: ${stats['total_cost']:.4f}\n\n"
    
    if stats['model_usage']:
        report += f"🤖 **Использование моделей:**\n"
        for model_name, usage in stats['model_usage'].items():
            if model_name == "assemblyai":
                report += f"• 🎤 AssemblyAI: {usage['requests']} запросов, ${usage['total_cost']:.4f} ({usage['total_hours']:.2f} часов)\n"
            else:
                model_display = "Pro" if "pro" in model_name else "Flash"
                report += f"• {model_display}: {usage['requests']} запросов, ${usage['total_cost']:.4f}\n"
    
    today = datetime.now().strftime("%Y-%m-%d")
    report += f"\n📅 Сегодня ({today}):\n"
    if today in stats['daily_stats']:
        today_stats = stats['daily_stats'][today]
        report += f"  Запросов: {today_stats['requests']}\n"
        report += f"  Стоимость: ${today_stats['cost']:.4f}\n"
        if today_stats['types']:
            report += f"  Типы запросов:\n"
            for req_type, count in today_stats['types'].items():
                type_display = {"study_guide": "Методички", "outline": "Конспекты"}.get(req_type, req_type)
                report += f"    - {type_display}: {count}\n"
    else:
        report += f"  Запросов: 0\n"
        report += f"  Стоимость: $0.0000\n"
        report += f"  Типы запросов: нет данных\n"
    
    report += f"\n💡 **Рекомендации:**\n"
    report += f"• Используйте Flash для экономии 80%\n"
    report += f"• Pro только для важных задач\n"
    report += f"• Команды: /model_flash, /model_pro"
    
    try:
        # Отправляем в канал мониторинга
        await context.bot.send_message(
            chat_id=ALERTS_CONFIG["monitoring_channel_id"],
            text=report,
            parse_mode='Markdown'
        )
        
        await update.message.reply_text(
            "✅ Статистика отправлена в канал мониторинга!",
            reply_markup=ReplyKeyboardMarkup(
                [[KeyboardButton("/help"), KeyboardButton("/status")]],
                one_time_keyboard=False,
                resize_keyboard=True,
            ),
        )
        
    except Exception as e:
        await update.message.reply_text(
            f"❌ Ошибка отправки в канал: {str(e)}\n\n"
            f"Убедитесь, что бот является администратором канала.",
            reply_markup=ReplyKeyboardMarkup(
                [[KeyboardButton("/help"), KeyboardButton("/status")]],
                one_time_keyboard=False,
                resize_keyboard=True,
            ),
        )

# --- Глобальный семафор для ограничения одновременных задач ---
MAX_CONCURRENT_TASKS = 2  # Можно увеличить при необходимости
processing_semaphore = asyncio.Semaphore(MAX_CONCURRENT_TASKS)

# --- Обёртка для ограничения одновременных задач ---
async def with_semaphore(update, context, handler_func):
    message = update.message if hasattr(update, 'message') and update.message else None
    acquired = False
    try:
        if processing_semaphore.locked():
            if message:
                await message.reply_text("⏳ Ваша задача поставлена в очередь. Пожалуйста, ожидайте...")
        await processing_semaphore.acquire()
        acquired = True
        if message:
            await message.reply_text("🚀 Ваша задача начала выполняться!")
        await handler_func(update, context)
    finally:
        if acquired:
            processing_semaphore.release()

# --- Обновлённые обработчики ---
async def handle_media_with_limit(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await with_semaphore(update, context, handle_media)

async def handle_text_with_limit(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await with_semaphore(update, context, handle_text)

def load_alerts_config():
    """Загружает конфигурацию алертов из файла."""
    try:
        if os.path.exists(ALERTS_CONFIG_FILE):
            with open(ALERTS_CONFIG_FILE, 'r', encoding='utf-8') as f:
                saved_config = json.load(f)
                # Обновляем только те поля, которые есть в файле
                for key, value in saved_config.items():
                    if key in ALERTS_CONFIG:
                        ALERTS_CONFIG[key] = value
                logger.info(f"Конфигурация алертов загружена: {saved_config}")
    except Exception as e:
        logger.warning(f"Ошибка загрузки конфигурации алертов: {e}")

def save_alerts_config():
    """Сохраняет конфигурацию алертов в файл."""
    try:
        with open(ALERTS_CONFIG_FILE, 'w', encoding='utf-8') as f:
            json.dump(ALERTS_CONFIG, f, indent=2, ensure_ascii=False)
        logger.info("Конфигурация алертов сохранена")
    except Exception as e:
        logger.warning(f"Ошибка сохранения конфигурации алертов: {e}")

# Загружаем конфигурацию при запуске
load_alerts_config()

# --- Запуск приложения ---

def main():
    """Запускает бота."""
    app = ApplicationBuilder().token(TELEGRAM_TOKEN).build()
    
    # Регистрируем CommandHandler
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("help", help_command))
    app.add_handler(CommandHandler("status", status_command))
    app.add_handler(CommandHandler("model_pro", model_pro_command))
    app.add_handler(CommandHandler("model_flash", model_flash_command))
    app.add_handler(CommandHandler("model_status", model_status_command))
    app.add_handler(CommandHandler("cost_stats", cost_stats_command))
    app.add_handler(CommandHandler("subscribe_alerts", subscribe_alerts_command))
    app.add_handler(CommandHandler("unsubscribe_alerts", unsubscribe_alerts_command))
    app.add_handler(CommandHandler("alerts_status", alerts_status_command))
    app.add_handler(CommandHandler("setup_monitoring_channel", setup_monitoring_channel_command))
    app.add_handler(CommandHandler("daily_report_time", daily_report_time_command))
    app.add_handler(CommandHandler("set_daily_report_time", set_daily_report_time_command))
    app.add_handler(CommandHandler("admin_help", admin_help_command))
    app.add_handler(CommandHandler("monitoring_status", monitoring_status_command))
    app.add_handler(CommandHandler("send_stats_to_channel", send_stats_to_channel_command))
    app.add_handler(CommandHandler("upload", upload_instruction))
    app.add_handler(CommandHandler("faq", faq_command))
    app.add_handler(CommandHandler("feedback", feedback_command))
    
    # Регистрируем MessageHandler для медиа
    app.add_handler(MessageHandler(filters.VIDEO | filters.AUDIO | filters.VOICE, handle_media_with_limit))
    
    # Обработчик для текстовых сообщений (кроме команд)
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, universal_text_handler))
    
    # Обработчик для инлайн-кнопок
    app.add_handler(CallbackQueryHandler(button_callback))
    
    # Функция для периодической очистки кеша
    def cleanup_scheduler():
        while True:
            time.sleep(1800)  # 30 минут
            cleanup_temp_files()
    
    # Функция для периодических алертов
    async def alerts_scheduler():
        while True:
            try:
                current_time = datetime.now()
                # Проверяем превышение лимитов каждый час
                await check_and_send_cost_alerts(app.bot)
                # (Удалено: автоматическая отправка ежедневного отчёта)
                await asyncio.sleep(3600)  # 1 час
            except Exception as e:
                logger.error(f"Ошибка в планировщике алертов: {e}")
                await asyncio.sleep(3600)  # 1 час
    
    # Запускаем очистку кеша в отдельном потоке
    cleanup_thread = threading.Thread(target=cleanup_scheduler, daemon=True)
    cleanup_thread.start()
    
    logger.info("🤖 Бот запущен.")
    
    # Запускаем планировщик алертов в отдельном потоке
    def run_alerts_scheduler():
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        try:
            loop.run_until_complete(alerts_scheduler())
        except Exception as e:
            logger.error(f"Ошибка в планировщике алертов: {e}")
        finally:
            loop.close()
    
    alerts_thread = threading.Thread(target=run_alerts_scheduler, daemon=True)
    alerts_thread.start()
    
    app.run_polling()

async def upload_instruction(update, context):
    text = (
        "Если ваш файл больше 50 МБ, загрузите его на Google Диск и пришлите ссылку:\n\n"
        "1. Откройте https://drive.google.com/\n"
        "2. Загрузите файл через «+ Новый» → «Загрузить файл»\n"
        "3. После загрузки — кликните по файлу правой кнопкой → «Получить ссылку»\n"
        "4. Выберите «Все, у кого есть ссылка» и скопируйте ссылку\n"
        "5. Отправьте ссылку мне в чат — я обработаю файл автоматически!"
    )
    await update.message.reply_text(text)

async def faq_command(update, context):
    text = (
        "❓ Часто задаваемые вопросы (FAQ)\n\n"
        "1. Какой максимальный размер файла?\n"
        "   — Telegram: до 50 МБ.\n"
        "   — YouTube: до 1 ГБ.\n"
        "   — Google Drive: до 2 ГБ.\n"
        "   — Прямая ссылка: до 1 ГБ.\n\n"
        "2. Какие форматы поддерживаются?\n"
        "   — Видео: MP4, AVI, MOV и др.\n"
        "   — Аудио: MP3, WAV, M4A, OGG и др.\n"
        "   — Голосовые сообщения Telegram.\n"
        "   — Публичные ссылки YouTube и Google Drive.\n\n"
        "3. Что делать, если файл слишком большой?\n"
        "   — Используйте /upload и загрузите файл на Google Диск, затем отправьте ссылку.\n\n"
        "4. Как ускорить обработку?\n"
        "   — Используйте файлы до 50 МБ, формат MP3, делите длинные записи на части.\n\n"
        "5. Если разделил видео на части — как получить итоговый материал?\n"
        "   — Для транскрипции: объедините тексты вручную. Для методички/конспекта — обработайте каждую часть отдельно.\n\n"
        "6. Как отправить отзыв или предложение?\n"
        "   — Используйте команду /feedback. Мы всегда рады вашим предложениям и замечаниям!\n\n"
        "7. Где узнать больше?\n"
        "   — Используйте /help или напишите /feedback.\n"
    )
    await update.message.reply_text(text)

# Глобальный словарь для хранения состояния ожидания отзыва
FEEDBACK_WAITING = set()

async def feedback_command(update, context):
    FEEDBACK_WAITING.add(update.message.from_user.id)
    text = (
        "💬 Мы всегда рады вашим отзывам и предложениям!\n\n"
        "Пожалуйста, напишите ваше сообщение (отзыв, предложение, замечание) одним следующим сообщением.\n\n"
        "Ваше сообщение будет автоматически отправлено администратору.\n\n"
        "Чтобы отменить — отправьте /cancel."
    )
    await update.message.reply_text(text)

async def handle_feedback_message(update, context):
    user_id = update.message.from_user.id
    if user_id in FEEDBACK_WAITING:
        FEEDBACK_WAITING.remove(user_id)
        feedback_channel_id = ALERTS_CONFIG["feedback_channel_id"]  # Канал DIAlog Feedback
        user = update.message.from_user
        feedback_text = (
            f"📝 Новый отзыв от пользователя @{user.username or user.id} (id: {user.id}):\n\n"
            f"{update.message.text}"
        )
        await context.bot.send_message(chat_id=feedback_channel_id, text=feedback_text)
        await update.message.reply_text("Спасибо! Ваше сообщение отправлено администратору.")
        return True
    return False

# В MessageHandler для текстовых сообщений добавить проверку handle_feedback_message
# Если handle_feedback_message вернул True — не выполнять остальную обработку (не запускать стандартные сценарии)
async def universal_text_handler(update, context):
    if await handle_feedback_message(update, context):
        return
    await handle_text_with_limit(update, context)

PROCESSED_TRANSCRIPTS_FILE = "data/processed_transcripts.json"

def load_processed_transcripts():
    if os.path.exists(PROCESSED_TRANSCRIPTS_FILE):
        try:
            with open(PROCESSED_TRANSCRIPTS_FILE, 'r', encoding='utf-8') as f:
                return set(json.load(f))
        except Exception:
            return set()
    return set()

def save_processed_transcripts(transcript_ids):
    try:
        with open(PROCESSED_TRANSCRIPTS_FILE, 'w', encoding='utf-8') as f:
            json.dump(list(transcript_ids), f, indent=2, ensure_ascii=False)
    except Exception as e:
        logger.warning(f"Ошибка сохранения processed_transcripts: {e}")

if __name__ == "__main__":
    main()
