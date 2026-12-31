import asyncio
import hashlib
import os
import tempfile
import logging
import traceback
import re
import sys
import platform
import time
import html
from datetime import datetime, timedelta, timezone
from collections import defaultdict, deque
from typing import NamedTuple, Optional
from dotenv import load_dotenv

try:
    from opencensus.ext.azure.log_exporter import AzureLogHandler
except ImportError:
    AzureLogHandler = None

from telegram import (
    Update, InlineKeyboardButton, InlineKeyboardMarkup, ReplyKeyboardRemove,
    BotCommand, BotCommandScopeChat,
)
from telegram.error import BadRequest
from telegram.ext import (
    ApplicationBuilder, CommandHandler, MessageHandler, CallbackQueryHandler,
    ContextTypes, filters, TypeHandler, ApplicationHandlerStop
)
from azure.ai.documentintelligence import DocumentIntelligenceClient
from azure.ai.documentintelligence.models import DocumentAnalysisFeature
from azure.core.credentials import AzureKeyCredential
from azure.cognitiveservices.speech import (
    SpeechConfig, SpeechSynthesizer, AudioConfig, ResultReason, CancellationReason,
    SpeechSynthesisOutputFormat
)
# --- Env setup ---
REQUIRED_VARS = [
    "AZURE_FORM_RECOGNIZER_ENDPOINT",
    "AZURE_FORM_RECOGNIZER_KEY",
    "AZURE_SPEECH_API_KEY",
    "AZURE_REGION",
    "TELEGRAM_API_TOKEN"
]
load_dotenv()
for v in REQUIRED_VARS:
    if not os.getenv(v):
        print(f"ERROR: Missing required environment variable: {v}", file=sys.stderr)
        exit(1)

# --- Logging setup with sensitive info filter ---
class SensitiveDataFilter(logging.Filter):
    # A bot token wherever it shows up: API calls (/bot123:AA...), file
    # downloads (/file/bot123%3AAA..., where the HTTP library writes the colon
    # as %3A) and the webhook path Telegram calls (/123:AA..., no "bot" before
    # it). The older pattern knew only the first form, so every downloaded file
    # put the token into the container log.
    _PATTERN = re.compile(r'(bot)?[0-9]{6,}(?::|%3A)[A-Za-z0-9_-]{30,}', re.IGNORECASE)

    def filter(self, record):
        record.msg = self._redact(record.msg)
        if record.args:
            if isinstance(record.args, dict):
                record.args = {k: self._redact(v) for k, v in record.args.items()}
            elif isinstance(record.args, tuple):
                record.args = tuple(self._redact(a) for a in record.args)
        # Pre-format to catch tokens inside non-string args (e.g. httpx.URL objects)
        try:
            formatted = record.getMessage()
            redacted = self._redact(formatted)
            if redacted != formatted:
                record.msg = redacted
                record.args = None
        except Exception:
            pass
        # An exception text can carry a request URL, and a handler reads the
        # exception itself (App Insights does), not the formatted line. When the
        # traceback holds a token, hand on its masked text and drop the object.
        if record.exc_info and record.exc_info[1] is not None:
            try:
                trace = ''.join(traceback.format_exception(*record.exc_info))
                if self._PATTERN.search(trace):
                    record.msg = f"{record.getMessage()}\n{self._redact(trace).rstrip()}"
                    record.args = None
                    record.exc_info = None
                    record.exc_text = None
            except Exception:
                pass
        return True

    def _redact(self, value):
        if isinstance(value, str):
            return self._PATTERN.sub(self._mask, value)
        if isinstance(value, bytes):
            return self._PATTERN.sub(self._mask, value.decode('utf-8', errors='ignore')).encode()
        return value

    @staticmethod
    def _mask(match):
        return (match.group(1) or '') + '<REDACTED>'

class _RedactingFormatter(logging.Formatter):
    """Masks the token in the finished line too: a traceback is added to the line
    after the filters have run, and an exception text can carry a request URL."""
    def format(self, record):
        return _log_filter._redact(super().format(record))


logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)
_log_filter = SensitiveDataFilter()
logging.getLogger().addFilter(_log_filter)
# On the bot's own logger as well: its records reach the App Insights handler
# (added below) before they reach the console handler and its filter.
logger.addFilter(_log_filter)
for handler in logging.getLogger().handlers:
    handler.addFilter(_log_filter)
    handler.setFormatter(_RedactingFormatter(logging.BASIC_FORMAT))
# httpx/httpcore log full URLs — filter those loggers directly too
for _lib in ('httpx', 'httpcore', 'telegram'):
    logging.getLogger(_lib).addFilter(_log_filter)
# The Azure SDK logs every HTTP request and answer with all headers at INFO:
# about 50 lines per storage call, which buries the bot's own lines.
logging.getLogger('azure.core.pipeline.policies.http_logging_policy').setLevel(logging.WARNING)

if AzureLogHandler:
    instrumentation_key = os.getenv("APPINSIGHTS_INSTRUMENTATIONKEY")
    if instrumentation_key:
        _insights_handler = AzureLogHandler(connection_string=f"InstrumentationKey={instrumentation_key}")
        _insights_handler.addFilter(_log_filter)
        _insights_handler.setFormatter(_RedactingFormatter("%(message)s"))
        logger.addHandler(_insights_handler)

# --- Constants and clients ---
# UI interface messages, keyed by 2-letter language code. The person chooses it
# with /interface, else it follows their Telegram client's language_code (see
# resolve_ui_lang). English ("en") is the fallback for any missing language or key.
# NOTE: this is the *interface* language. The *content* language (for OCR/TTS) is
# detected per page, or pinned with /language.
MESSAGES = {
    "en": {
        "welcome": "👋 Welcome to Yonchee Text2Speech bot!",
        "help": (
            "Send me PDFs or images (JPG, PNG, TIFF, BMP, WebP, up to 17 MB and 500 pages).\n"
            "I'll extract the text and send it to you as an audio message!\n\n"
            "⏱ If the bot hasn't been used in a while, the first response may take up to a minute: the bot has to wake up."
        ),
        "unsupported_file": "❌ Unsupported file type or file too large. Please send a PDF, JPEG, PNG, TIFF, BMP, or WebP file (max 17MB).",
        "processing": "⏳ Processing your file and generating audio, please wait...",
        "no_text": "No text found in the document.",
        "synthesis_error": "An internal error occurred during speech synthesis. Please try again later.",
        "playback_tip": "Tip: Tap the 1x badge on the audio to change playback speed.",
        "generic_error": "❌ An internal error occurred while processing your request. Please try again later.",
        "analyzing": "🔎 Reading the document…",
        "detected_lang": "🔎 Detected language: {lang}.",
        "generating_audio": "⏳ Generating audio…",
        "choose_language": "🔊 Which language is the text in? Choose below:",
        "detected_choice": "✅ {lang} — detected",
        "using_default": "🗣 Using your saved language: {lang}.",
        "language_menu": "🌐 Choose a default language for audio. I'll always use it. Pick “Auto-detect” to go back to automatic.",
        "auto_button": "🔄 Auto-detect",
        "default_set": "✅ Default language set: {lang}.",
        "default_auto": "✅ Auto-detect enabled — I'll detect each document's language.",
        "lang_hint": "🌐 By default I detect the document's language automatically. If I get it wrong, or to always use a specific language, tap /language.",
        "start_free_quota": "🆓 You get {free_total} free requests every day. Check your balance anytime with /limits.",
        "bot_description": "Send a photo or PDF and I'll read the text aloud as a voice message. I detect the language automatically — or set one with /language. Made to help people with low vision.",
        "bot_short_description": "Photo/PDF → voice message. Automatic language detection. Helps people with low vision.",
        "feedback_prompt": "📝 Please type your feedback in the next message — I'll pass it on. (You can also use /feedback your text.)",
        "feedback_thanks": "🙏 Thank you for your feedback!",
        "support_menu": "💙 Support the project (donate)\n\nChoose a coffee cup pack to get bonus requests:",
        "support_pack_1": "☕ One cup · +50",
        "support_pack_2": "☕☕ Two cups · +150",
        "support_pack_3": "☕☕☕ Three cups · +300",
        "support_custom_button": "💰 Custom amount",
        "support_custom": "💡 Custom amount flow is next. For now, use coffee cup packs.",
        "support_bonus_activated": "✅ Bonus activated: +{bonus} requests until {bonus_until}.",
        "support_payment_pending": "⏳ Your request has been sent to the bot's author. You will get a message here once it is approved.",
        "support_request_auto": "⏳ Your request has been sent to the bot's author. If there is no answer in {minutes} min, the extra requests are added automatically: just send your page again.",
        "support_request_rejected": "❌ Your request for more was not approved. New free requests arrive at midnight UTC.",
        "precost_prompt": "⚠️ This file may consume about {cost} requests due to size/type. Continue?",
        "precost_continue_button": "✅ Continue",
        "precost_cancel_button": "✖️ Cancel",
        "precost_cancelled": "Canceled. File processing was not started.",
        "limits_status": "📊 Limits\n\nFree today: {free_left}/{free_total}\nBonus credits: {bonus_left}\nBonus valid until: {bonus_until}",
        "limit_reached": "⚠️ Today's free requests are used up (daily limit: {free_total}). New ones arrive at midnight UTC.",
        "limit_not_enough": "⚠️ This file needs {cost} requests, and you have {left} left for today. A photo of one page takes one request.",
        "limit_more_hint": "Need more today? Tap the button below. The request goes to the bot's author; there is nothing to pay.",
        "limit_more_button": "➕ Ask for more requests",
        "mission_intro": "☕ Funding accessibility\n\nYonchee was created to help people who find reading difficult. The name is connected to Ivan (Yonchee), whose eyesight worsened significantly in his youth, and that became the starting point for this product idea.",
        "mission_short_audio": "Yonchee helps people who find reading difficult by turning photos and PDFs into voice messages inside Telegram.",
        "onboarding_start_button": "🚀 Start",
        "onboarding_listen_button": "🔊 Listen to mission",
        "onboarding_started": "Great. Send a photo or PDF, and I'll turn the text into a voice message.",
        "mission_audio_error": "I couldn't generate mission audio right now. Please try again in a bit.",
        # The interface language (/interface). `lang_name` is the language's own name
        # on its button; the buttons carry no flag, because a screen reader says
        # "flag of ..." before the name. `interface_hint` is said by /start and /help
        # only: `help` follows every page, and a listener would hear it each time.
        "lang_name": "English",
        "interface_menu": "🌐 Choose the language of my messages and buttons. The language I read documents in is set separately: /language.",
        "interface_hint": "🌐 The language of my messages and buttons: /interface.",
        "limits_hint": "🆓 How many requests you have left today: /limits.",
        "interface_auto_button": "Automatic, as in Telegram",
        "interface_current": "{lang} — current",
        "interface_set": "✅ Interface language: {lang}.",
        "interface_auto_set": "✅ The interface follows the language of your Telegram again. Now: {lang}.",
        "cmd_help": "How to use the bot",
        "cmd_language": "Audio language",
        "cmd_interface": "Interface language",
        "cmd_feedback": "Send feedback",
    },
    "ru": {
        "welcome": "👋 Добро пожаловать в бот Yonchee Text2Speech!",
        "help": (
            "Отправьте мне PDF или изображения (JPG, PNG, TIFF, BMP, WebP, до 17 МБ и 500 страниц).\n"
            "Я распознаю текст и пришлю его вам голосовым сообщением!\n\n"
            "⏱ Если ботом давно не пользовались, первый ответ может занять до минуты — боту нужно «проснуться»."
        ),
        "unsupported_file": "❌ Неподдерживаемый тип файла или слишком большой файл. Пришлите PDF, JPEG, PNG, TIFF, BMP или WebP (до 17 МБ).",
        "processing": "⏳ Обрабатываю файл и генерирую аудио, подождите...",
        "no_text": "В документе не найден текст.",
        "synthesis_error": "Произошла внутренняя ошибка при синтезе речи. Попробуйте позже.",
        "playback_tip": "Подсказка: нажмите на значок 1x у аудио, чтобы изменить скорость воспроизведения.",
        "generic_error": "❌ Произошла внутренняя ошибка при обработке запроса. Попробуйте позже.",
        "analyzing": "🔎 Читаю документ…",
        "detected_lang": "🔎 Определил язык: {lang}.",
        "generating_audio": "⏳ Генерирую аудио…",
        "choose_language": "🔊 На каком языке текст? Выберите ниже:",
        "detected_choice": "✅ {lang} — определён",
        "using_default": "🗣 Использую сохранённый язык: {lang}.",
        "language_menu": "🌐 Выберите язык озвучки по умолчанию. Я всегда буду его использовать. «Авто-определение» — вернуться к автоматическому выбору.",
        "auto_button": "🔄 Авто-определение",
        "default_set": "✅ Язык по умолчанию установлен: {lang}.",
        "default_auto": "✅ Включено авто-определение — буду определять язык каждого документа.",
        "lang_hint": "🌐 По умолчанию я определяю язык документа автоматически. Если язык определён неверно — или чтобы всегда использовать конкретный — нажмите /language.",
        "start_free_quota": "🆓 Каждый день у тебя есть {free_total} бесплатных запросов. Баланс всегда можно посмотреть через /limits.",
        "bot_description": "Пришлите фото или PDF, и я прочитаю текст вслух голосовым сообщением. Язык определяю автоматически — или задайте его через /language. Создан, чтобы помогать людям со слабым зрением.",
        "bot_short_description": "Фото/PDF → голосовое сообщение. Автоопределение языка. Помогает людям со слабым зрением.",
        "feedback_prompt": "📝 Напишите ваш отзыв следующим сообщением — я его передам. (Можно и так: /feedback ваш текст.)",
        "feedback_thanks": "🙏 Спасибо за отзыв!",
        "support_menu": "💙 Поддержать проект (донат)\n\nВыберите пакет «чашка кофе», чтобы получить бонусные запросы:",
        "support_pack_1": "☕ Одна чашка · +50",
        "support_pack_2": "☕☕ Две чашки · +150",
        "support_pack_3": "☕☕☕ Три чашки · +300",
        "support_custom_button": "💰 Своя сумма",
        "support_custom": "💡 Поток «своя сумма» будет следующим шагом. Пока используйте пакеты «чашка кофе».",
        "support_bonus_activated": "✅ Бонус активирован: +{bonus} запросов до {bonus_until}.",
        "support_payment_pending": "⏳ Запрос отправлен автору бота. Когда он его одобрит, вы получите сообщение здесь.",
        "support_request_auto": "⏳ Запрос отправлен автору бота. Если за {minutes} мин ответа не будет, дополнительные запросы добавятся автоматически: просто отправьте страницу ещё раз.",
        "support_request_rejected": "❌ Просьба о дополнительных запросах не одобрена. Новые бесплатные запросы появятся в полночь по UTC.",
        "precost_prompt": "⚠️ Из-за размера/типа этот файл может списать около {cost} запросов. Продолжить?",
        "precost_continue_button": "✅ Продолжить",
        "precost_cancel_button": "✖️ Отмена",
        "precost_cancelled": "Отменено. Обработка файла не запускалась.",
        "limits_status": "📊 Лимиты\n\nБесплатно сегодня: {free_left}/{free_total}\nБонусные запросы: {bonus_left}\nБонус действует до: {bonus_until}",
        "limit_reached": "⚠️ Бесплатные запросы на сегодня закончились (лимит: {free_total} в день). Новые появятся в полночь по UTC.",
        "limit_not_enough": "⚠️ Этому файлу нужно запросов: {cost}, а на сегодня осталось: {left}. Фото одной страницы занимает один запрос.",
        "limit_more_hint": "Нужно больше уже сегодня? Нажмите кнопку ниже. Запрос уйдёт автору бота, платить ничего не нужно.",
        "limit_more_button": "➕ Попросить ещё запросы",
        "mission_intro": "☕ Финансирование доступности\n\nYonchee создан, чтобы помогать людям, которым сложно читать. Название связано с Иваном (Yonchee): в юности у него значительно ухудшилось зрение, и это стало отправной точкой идеи продукта.",
        # Audio-only (never displayed): Latin tokens are spelled phonetically so the
        # Russian neural voice doesn't mangle them (PDF -> "пи-ди-эф", brand -> "Йончи").
        "mission_short_audio": "Йончи помогает людям, которым сложно читать, превращая фото и пи-ди-эф в голосовые сообщения внутри Телеграма.",
        "onboarding_start_button": "🚀 Начать",
        "onboarding_listen_button": "🔊 Прослушать миссию",
        "onboarding_started": "Отлично. Отправьте фото или PDF, и я превращу текст в голосовое сообщение.",
        "mission_audio_error": "Сейчас не удалось сгенерировать аудио миссии. Попробуйте чуть позже.",
        "lang_name": "Русский",
        "interface_menu": "🌐 Выберите язык моих сообщений и кнопок. Язык, на котором я читаю документы, задаётся отдельно: /language.",
        "interface_hint": "🌐 Язык моих сообщений и кнопок: /interface.",
        "limits_hint": "🆓 Сколько запросов осталось на сегодня: /limits.",
        "interface_auto_button": "Автоматически, как в Telegram",
        "interface_current": "{lang} — сейчас",
        "interface_set": "✅ Язык интерфейса: {lang}.",
        "interface_auto_set": "✅ Интерфейс снова следует языку вашего Telegram. Сейчас: {lang}.",
        "cmd_help": "Как пользоваться ботом",
        "cmd_language": "Язык озвучки",
        "cmd_interface": "Язык интерфейса",
        "cmd_feedback": "Оставить отзыв",
    },
    "uk": {
        "welcome": "👋 Ласкаво просимо до бота Yonchee Text2Speech!",
        "help": (
            "Надішліть мені PDF або зображення (JPG, PNG, TIFF, BMP, WebP, до 17 МБ і 500 сторінок).\n"
            "Я розпізнаю текст і надішлю його вам голосовим повідомленням!\n\n"
            "⏱ Якщо ботом давно не користувалися, перша відповідь може зайняти до хвилини — боту потрібно «прокинутися»."
        ),
        "unsupported_file": "❌ Непідтримуваний тип файлу або завеликий файл. Надішліть PDF, JPEG, PNG, TIFF, BMP або WebP (до 17 МБ).",
        "processing": "⏳ Обробляю файл і генерую аудіо, зачекайте...",
        "no_text": "У документі не знайдено тексту.",
        "synthesis_error": "Сталася внутрішня помилка під час синтезу мовлення. Спробуйте пізніше.",
        "playback_tip": "Підказка: натисніть на позначку 1x на аудіо, щоб змінити швидкість відтворення.",
        "generic_error": "❌ Сталася внутрішня помилка під час обробки запиту. Спробуйте пізніше.",
        "analyzing": "🔎 Читаю документ…",
        "detected_lang": "🔎 Визначив мову: {lang}.",
        "generating_audio": "⏳ Генерую аудіо…",
        "choose_language": "🔊 Якою мовою текст? Оберіть нижче:",
        "detected_choice": "✅ {lang} — визначено",
        "using_default": "🗣 Використовую збережену мову: {lang}.",
        "language_menu": "🌐 Оберіть мову озвучення за замовчуванням. Я завжди її використовуватиму. «Авто-визначення» — повернутися до автоматичного вибору.",
        "auto_button": "🔄 Авто-визначення",
        "default_set": "✅ Мову за замовчуванням встановлено: {lang}.",
        "default_auto": "✅ Увімкнено авто-визначення — визначатиму мову кожного документа.",
        "lang_hint": "🌐 За замовчуванням я визначаю мову документа автоматично. Якщо мову визначено неправильно — або щоб завжди використовувати певну — натисніть /language.",
        "start_free_quota": "🆓 Щодня в тебе є {free_total} безкоштовних запитів. Баланс завжди можна переглянути через /limits.",
        "bot_description": "Надішліть фото або PDF, і я прочитаю текст уголос голосовим повідомленням. Мову визначаю автоматично — або задайте її через /language. Створений, щоб допомагати людям зі слабким зором.",
        "bot_short_description": "Фото/PDF → голосове повідомлення. Автовизначення мови. Допомагає людям зі слабким зором.",
        "feedback_prompt": "📝 Напишіть ваш відгук наступним повідомленням — я його передам. (Можна й так: /feedback ваш текст.)",
        "feedback_thanks": "🙏 Дякуємо за відгук!",
        "support_menu": "💙 Підтримати проєкт (донат)\n\nОберіть пакет «чашка кави», щоб отримати бонусні запити:",
        "support_pack_1": "☕ Одна чашка · +50",
        "support_pack_2": "☕☕ Дві чашки · +150",
        "support_pack_3": "☕☕☕ Три чашки · +300",
        "support_custom_button": "💰 Своя сума",
        "support_custom": "💡 Потік «своя сума» буде наступним кроком. Поки використовуйте пакети «чашка кави».",
        "support_bonus_activated": "✅ Бонус активовано: +{bonus} запитів до {bonus_until}.",
        "support_payment_pending": "⏳ Запит надіслано авторові бота. Коли він його схвалить, ви отримаєте повідомлення тут.",
        "support_request_auto": "⏳ Запит надіслано авторові бота. Якщо за {minutes} хв відповіді не буде, додаткові запити додадуться автоматично: просто надішліть сторінку ще раз.",
        "support_request_rejected": "❌ Прохання про додаткові запити не схвалено. Нові безкоштовні запити з'являться опівночі за UTC.",
        "precost_prompt": "⚠️ Через розмір/тип цей файл може списати близько {cost} запитів. Продовжити?",
        "precost_continue_button": "✅ Продовжити",
        "precost_cancel_button": "✖️ Скасувати",
        "precost_cancelled": "Скасовано. Обробку файлу не запущено.",
        "limits_status": "📊 Ліміти\n\nБезкоштовно сьогодні: {free_left}/{free_total}\nБонусні запити: {bonus_left}\nБонус діє до: {bonus_until}",
        "limit_reached": "⚠️ Безкоштовні запити на сьогодні закінчилися (ліміт: {free_total} на день). Нові з'являться опівночі за UTC.",
        "limit_not_enough": "⚠️ Цьому файлу потрібно запитів: {cost}, а на сьогодні залишилося: {left}. Фото однієї сторінки займає один запит.",
        "limit_more_hint": "Потрібно більше вже сьогодні? Натисніть кнопку нижче. Запит піде авторові бота, платити нічого не потрібно.",
        "limit_more_button": "➕ Попросити ще запити",
        "mission_intro": "☕ Фінансування доступності\n\nYonchee створено, щоб допомагати людям, яким складно читати. Назва пов'язана з Іваном (Yonchee): у юності в нього значно погіршився зір, і це стало відправною точкою ідеї продукту.",
        # Audio-only, like the Russian one: Latin tokens are spelled the way the
        # Ukrainian voice should say them.
        "mission_short_audio": "Йончі допомагає людям, яким складно читати: перетворює фото та пі-ді-еф на голосові повідомлення просто в Телеграмі.",
        "onboarding_start_button": "🚀 Почати",
        "onboarding_listen_button": "🔊 Прослухати місію",
        "onboarding_started": "Чудово. Надішліть фото або PDF, і я перетворю текст на голосове повідомлення.",
        "mission_audio_error": "Зараз не вдалося згенерувати аудіо місії. Спробуйте трохи пізніше.",
        "lang_name": "Українська",
        "interface_menu": "🌐 Оберіть мову моїх повідомлень і кнопок. Мова, якою я читаю документи, задається окремо: /language.",
        "interface_hint": "🌐 Мова моїх повідомлень і кнопок: /interface.",
        "limits_hint": "🆓 Скільки запитів залишилося на сьогодні: /limits.",
        "interface_auto_button": "Автоматично, як у Telegram",
        "interface_current": "{lang} — зараз",
        "interface_set": "✅ Мова інтерфейсу: {lang}.",
        "interface_auto_set": "✅ Інтерфейс знову відповідає мові вашого Telegram. Зараз: {lang}.",
        "cmd_help": "Як користуватися ботом",
        "cmd_language": "Мова озвучення",
        "cmd_interface": "Мова інтерфейсу",
        "cmd_feedback": "Залишити відгук",
    },
    "es": {
        "welcome": "👋 ¡Bienvenido al bot Yonchee Text2Speech!",
        "help": (
            "Envíame archivos PDF o imágenes (JPG, PNG, TIFF, BMP, WebP, hasta 17 MB y 500 páginas).\n"
            "¡Extraeré el texto y te lo enviaré como mensaje de voz!\n\n"
            "⏱ Si el bot no se ha usado en un tiempo, la primera respuesta puede tardar hasta un minuto en activarse."
        ),
        "unsupported_file": "❌ Tipo de archivo no compatible o archivo demasiado grande. Envía un PDF, JPEG, PNG, TIFF, BMP o WebP (máx. 17 MB).",
        "processing": "⏳ Procesando tu archivo y generando el audio, espera por favor...",
        "no_text": "No se encontró texto en el documento.",
        "synthesis_error": "Ocurrió un error interno durante la síntesis de voz. Inténtalo de nuevo más tarde.",
        "playback_tip": "Consejo: toca la insignia 1x del audio para cambiar la velocidad de reproducción.",
        "generic_error": "❌ Ocurrió un error interno al procesar tu solicitud. Inténtalo de nuevo más tarde.",
        "analyzing": "🔎 Leyendo el documento…",
        "detected_lang": "🔎 Idioma detectado: {lang}.",
        "generating_audio": "⏳ Generando el audio…",
        "choose_language": "🔊 ¿En qué idioma está el texto? Elige abajo:",
        "detected_choice": "✅ {lang} — detectado",
        "using_default": "🗣 Usando tu idioma guardado: {lang}.",
        "language_menu": "🌐 Elige un idioma predeterminado para el audio. Lo usaré siempre. Elige «Detección automática» para volver al modo automático.",
        "auto_button": "🔄 Detección automática",
        "default_set": "✅ Idioma predeterminado establecido: {lang}.",
        "default_auto": "✅ Detección automática activada: detectaré el idioma de cada documento.",
        "lang_hint": "🌐 Por defecto detecto el idioma del documento automáticamente. Si me equivoco, o para usar siempre un idioma concreto, toca /language.",
        "start_free_quota": "🆓 Tienes {free_total} solicitudes gratis cada día. Consulta tu saldo cuando quieras con /limits.",
        "bot_description": "Envía una foto o PDF y leeré el texto en voz alta como mensaje de voz. Detecto el idioma automáticamente — o configúralo con /language. Creado para ayudar a personas con baja visión.",
        "bot_short_description": "Foto/PDF → mensaje de voz. Detección automática de idioma. Ayuda a personas con baja visión.",
        "feedback_prompt": "📝 Escribe tu comentario en el siguiente mensaje — lo transmitiré. (También puedes usar /feedback tu texto.)",
        "feedback_thanks": "🙏 ¡Gracias por tu comentario!",
        "support_menu": "💙 Apoyar el proyecto (donar)\n\nElige un paquete tipo taza de cafe para obtener solicitudes extra:",
        "support_pack_1": "☕ Una taza · +50",
        "support_pack_2": "☕☕ Dos tazas · +150",
        "support_pack_3": "☕☕☕ Tres tazas · +300",
        "support_custom_button": "💰 Monto propio",
        "support_custom": "💡 El flujo de monto propio sera el siguiente paso. Por ahora usa los paquetes de taza de cafe.",
        "support_bonus_activated": "✅ Bono activado: +{bonus} solicitudes hasta {bonus_until}.",
        "support_payment_pending": "⏳ Tu solicitud se ha enviado al autor del bot. Recibirás un mensaje aquí cuando la apruebe.",
        "support_request_auto": "⏳ Tu solicitud se ha enviado al autor del bot. Si no hay respuesta en {minutes} min, las solicitudes extra se añaden automáticamente: vuelve a enviar tu página.",
        "support_request_rejected": "❌ Tu petición de más solicitudes no fue aprobada. Habrá nuevas solicitudes gratis a medianoche UTC.",
        "precost_prompt": "⚠️ Este archivo puede consumir alrededor de {cost} solicitudes por tamano/tipo. Continuar?",
        "precost_continue_button": "✅ Continuar",
        "precost_cancel_button": "✖️ Cancelar",
        "precost_cancelled": "Cancelado. El procesamiento del archivo no se inicio.",
        "limits_status": "📊 Límites\n\nGratis hoy: {free_left}/{free_total}\nSolicitudes de bono: {bonus_left}\nBono válido hasta: {bonus_until}",
        "limit_reached": "⚠️ Las solicitudes gratis de hoy se han agotado (límite: {free_total} al día). Habrá nuevas a medianoche UTC.",
        "limit_not_enough": "⚠️ Este archivo necesita {cost} solicitudes. Disponibles hoy: {left}. Una foto de una página gasta una solicitud.",
        "limit_more_hint": "¿Necesitas más hoy? Toca el botón de abajo. La solicitud llega al autor del bot; no hay que pagar nada.",
        "limit_more_button": "➕ Pedir más solicitudes",
        "mission_intro": "☕ Financiar la accesibilidad\n\nYonchee se creó para ayudar a las personas a las que les cuesta leer. El nombre está ligado a Iván (Yonchee): en su juventud su vista empeoró mucho, y ese fue el punto de partida de la idea de este producto.",
        # Audio-only: the brand is spelled the way the Spanish voice should say it.
        "mission_short_audio": "Yonchi ayuda a las personas a las que les cuesta leer: convierte fotos y archivos PDF en mensajes de voz dentro de Telegram.",
        "onboarding_start_button": "🚀 Empezar",
        "onboarding_listen_button": "🔊 Escuchar la misión",
        "onboarding_started": "Genial. Envía una foto o un PDF y convertiré el texto en un mensaje de voz.",
        "mission_audio_error": "Ahora mismo no he podido generar el audio de la misión. Inténtalo de nuevo en un rato.",
        "lang_name": "Español",
        "interface_menu": "🌐 Elige el idioma de mis mensajes y botones. El idioma en el que leo los documentos se elige aparte: /language.",
        "interface_hint": "🌐 El idioma de mis mensajes y botones: /interface.",
        "limits_hint": "🆓 Cuántas solicitudes te quedan hoy: /limits.",
        "interface_auto_button": "Automático, como en Telegram",
        "interface_current": "{lang} — actual",
        "interface_set": "✅ Idioma de la interfaz: {lang}.",
        "interface_auto_set": "✅ La interfaz vuelve a seguir el idioma de tu Telegram. Ahora: {lang}.",
        "cmd_help": "Cómo usar el bot",
        "cmd_language": "Idioma del audio",
        "cmd_interface": "Idioma de la interfaz",
        "cmd_feedback": "Enviar un comentario",
    },
    "de": {
        "welcome": "👋 Willkommen beim Yonchee Text2Speech-Bot!",
        "help": (
            "Schick mir PDFs oder Bilder (JPG, PNG, TIFF, BMP, WebP, bis zu 17 MB und 500 Seiten).\n"
            "Ich extrahiere den Text und sende ihn dir als Sprachnachricht!\n\n"
            "⏱ Wenn der Bot eine Weile nicht genutzt wurde, kann die erste Antwort bis zu einer Minute dauern (Aufwachen)."
        ),
        "unsupported_file": "❌ Nicht unterstützter Dateityp oder Datei zu groß. Bitte sende eine PDF-, JPEG-, PNG-, TIFF-, BMP- oder WebP-Datei (max. 17 MB).",
        "processing": "⏳ Deine Datei wird verarbeitet und das Audio erstellt, bitte warten...",
        "no_text": "Im Dokument wurde kein Text gefunden.",
        "synthesis_error": "Bei der Sprachsynthese ist ein interner Fehler aufgetreten. Bitte versuche es später erneut.",
        "playback_tip": "Tipp: Tippe auf das 1x-Symbol am Audio, um die Wiedergabegeschwindigkeit zu ändern.",
        "generic_error": "❌ Bei der Verarbeitung deiner Anfrage ist ein interner Fehler aufgetreten. Bitte versuche es später erneut.",
        "analyzing": "🔎 Dokument wird gelesen…",
        "detected_lang": "🔎 Erkannte Sprache: {lang}.",
        "generating_audio": "⏳ Audio wird erstellt…",
        "choose_language": "🔊 In welcher Sprache ist der Text? Bitte unten wählen:",
        "detected_choice": "✅ {lang} — erkannt",
        "using_default": "🗣 Ich verwende deine gespeicherte Sprache: {lang}.",
        "language_menu": "🌐 Wähle eine Standardsprache für die Audioausgabe. Ich verwende sie immer. Wähle „Automatisch erkennen“, um zur Automatik zurückzukehren.",
        "auto_button": "🔄 Automatisch erkennen",
        "default_set": "✅ Standardsprache festgelegt: {lang}.",
        "default_auto": "✅ Automatische Erkennung aktiviert – ich erkenne die Sprache jedes Dokuments.",
        "lang_hint": "🌐 Standardmäßig erkenne ich die Sprache des Dokuments automatisch. Wenn ich falsch liege, oder für eine feste Sprache, tippe auf /language.",
        "start_free_quota": "🆓 Du hast jeden Tag {free_total} kostenlose Anfragen. Deinen Stand siehst du jederzeit mit /limits.",
        "bot_description": "Sende ein Foto oder PDF und ich lese den Text als Sprachnachricht vor. Die Sprache erkenne ich automatisch — oder lege sie mit /language fest. Für Menschen mit Sehbehinderung.",
        "bot_short_description": "Foto/PDF → Sprachnachricht. Automatische Spracherkennung. Für Menschen mit Sehbehinderung.",
        "feedback_prompt": "📝 Schreib dein Feedback in die nächste Nachricht — ich leite es weiter. (Oder nutze /feedback dein Text.)",
        "feedback_thanks": "🙏 Danke für dein Feedback!",
        "support_menu": "💙 Das Projekt unterstuetzen (Spende)\n\nWaehle ein Kaffeetassen-Paket fuer Bonus-Anfragen:",
        "support_pack_1": "☕ Eine Tasse · +50",
        "support_pack_2": "☕☕ Zwei Tassen · +150",
        "support_pack_3": "☕☕☕ Drei Tassen · +300",
        "support_custom_button": "💰 Eigener Betrag",
        "support_custom": "💡 Der Flow fuer eigenen Betrag kommt als naechster Schritt. Nutze vorerst die Kaffeetassen-Pakete.",
        "support_bonus_activated": "✅ Bonus aktiviert: +{bonus} Anfragen bis {bonus_until}.",
        "support_payment_pending": "⏳ Deine Anfrage wurde an den Autor des Bots gesendet. Sobald er sie freigibt, bekommst du hier eine Nachricht.",
        "support_request_auto": "⏳ Deine Anfrage wurde an den Autor des Bots gesendet. Kommt in {minutes} Min. keine Antwort, werden die zusätzlichen Anfragen automatisch hinzugefügt: Schick deine Seite dann einfach noch einmal.",
        "support_request_rejected": "❌ Deine Bitte um mehr Anfragen wurde nicht freigegeben. Neue kostenlose Anfragen gibt es um Mitternacht UTC.",
        "precost_prompt": "⚠️ Diese Datei kann wegen Groesse/Typ etwa {cost} Anfragen verbrauchen. Fortfahren?",
        "precost_continue_button": "✅ Fortfahren",
        "precost_cancel_button": "✖️ Abbrechen",
        "precost_cancelled": "Abgebrochen. Die Dateiverarbeitung wurde nicht gestartet.",
        "limits_status": "📊 Limits\n\nHeute kostenlos: {free_left}/{free_total}\nBonus-Anfragen: {bonus_left}\nBonus gültig bis: {bonus_until}",
        "limit_reached": "⚠️ Die kostenlosen Anfragen für heute sind aufgebraucht (Limit: {free_total} pro Tag). Neue gibt es um Mitternacht UTC.",
        "limit_not_enough": "⚠️ Diese Datei braucht {cost} Anfragen. Heute noch verfügbar: {left}. Ein Foto einer Seite braucht eine Anfrage.",
        "limit_more_hint": "Brauchst du heute noch mehr? Tippe auf die Schaltfläche unten. Die Anfrage geht an den Autor des Bots; du musst nichts bezahlen.",
        "limit_more_button": "➕ Um mehr Anfragen bitten",
        "mission_intro": "☕ Barrierefreiheit finanzieren\n\nYonchee wurde entwickelt, um Menschen zu helfen, denen das Lesen schwerfällt. Der Name geht auf Ivan (Yonchee) zurück: In seiner Jugend verschlechterte sich sein Sehvermögen stark, und das war der Ausgangspunkt für die Idee zu diesem Produkt.",
        # Audio-only: the brand is spelled the way the German voice should say it.
        "mission_short_audio": "Jontschi hilft Menschen, denen das Lesen schwerfällt: Der Bot macht aus Fotos und PDF-Dateien Sprachnachrichten direkt in Telegram.",
        "onboarding_start_button": "🚀 Loslegen",
        "onboarding_listen_button": "🔊 Mission anhören",
        "onboarding_started": "Super. Sende ein Foto oder eine PDF-Datei, und ich mache aus dem Text eine Sprachnachricht.",
        "mission_audio_error": "Das Audio zur Mission konnte gerade nicht erzeugt werden. Versuch es bitte gleich noch einmal.",
        "lang_name": "Deutsch",
        "interface_menu": "🌐 Wähle die Sprache meiner Nachrichten und Schaltflächen. Die Sprache, in der ich Dokumente vorlese, stellst du getrennt ein: /language.",
        "interface_hint": "🌐 Die Sprache meiner Nachrichten und Schaltflächen: /interface.",
        "limits_hint": "🆓 Wie viele Anfragen du heute noch hast: /limits.",
        "interface_auto_button": "Automatisch, wie in Telegram",
        "interface_current": "{lang} — aktuell",
        "interface_set": "✅ Sprache der Oberfläche: {lang}.",
        "interface_auto_set": "✅ Die Oberfläche folgt wieder der Sprache deines Telegram. Jetzt: {lang}.",
        "cmd_help": "So benutzt du den Bot",
        "cmd_language": "Audiosprache",
        "cmd_interface": "Sprache der Oberfläche",
        "cmd_feedback": "Feedback senden",
    },
    "fr": {
        "welcome": "👋 Bienvenue sur le bot Yonchee Text2Speech !",
        "help": (
            "Envoie-moi des PDF ou des images (JPG, PNG, TIFF, BMP, WebP, jusqu'à 17 Mo et 500 pages).\n"
            "J'extrais le texte et je te l'envoie sous forme de message vocal !\n\n"
            "⏱ Si le bot n'a pas été utilisé depuis un moment, la première réponse peut prendre jusqu'à une minute (réveil)."
        ),
        "unsupported_file": "❌ Type de fichier non pris en charge ou fichier trop volumineux. Envoie un fichier PDF, JPEG, PNG, TIFF, BMP ou WebP (max. 17 Mo).",
        "processing": "⏳ Traitement de ton fichier et génération de l'audio, patiente...",
        "no_text": "Aucun texte trouvé dans le document.",
        "synthesis_error": "Une erreur interne s'est produite lors de la synthèse vocale. Réessaie plus tard.",
        "playback_tip": "Astuce : appuie sur le badge 1x de l'audio pour changer la vitesse de lecture.",
        "generic_error": "❌ Une erreur interne s'est produite lors du traitement de ta demande. Réessaie plus tard.",
        "analyzing": "🔎 Lecture du document…",
        "detected_lang": "🔎 Langue détectée : {lang}.",
        "generating_audio": "⏳ Génération de l'audio…",
        "choose_language": "🔊 Dans quelle langue est le texte ? Choisis ci-dessous :",
        "detected_choice": "✅ {lang} — détectée",
        "using_default": "🗣 J'utilise ta langue enregistrée : {lang}.",
        "language_menu": "🌐 Choisis une langue par défaut pour l'audio. Je l'utiliserai toujours. Choisis « Détection automatique » pour revenir au mode automatique.",
        "auto_button": "🔄 Détection automatique",
        "default_set": "✅ Langue par défaut définie : {lang}.",
        "default_auto": "✅ Détection automatique activée — je détecterai la langue de chaque document.",
        "lang_hint": "🌐 Par défaut, je détecte automatiquement la langue du document. Si je me trompe, ou pour toujours utiliser une langue précise, tape sur /language.",
        "start_free_quota": "🆓 Tu as {free_total} requêtes gratuites chaque jour. Vérifie ton solde à tout moment avec /limits.",
        "bot_description": "Envoie une photo ou un PDF et je lis le texte à voix haute en message vocal. Je détecte la langue automatiquement — ou définis-la avec /language. Conçu pour aider les personnes malvoyantes.",
        "bot_short_description": "Photo/PDF → message vocal. Détection automatique de la langue. Aide les personnes malvoyantes.",
        "feedback_prompt": "📝 Écris ton retour dans le prochain message — je le transmettrai. (Tu peux aussi utiliser /feedback ton texte.)",
        "feedback_thanks": "🙏 Merci pour ton retour !",
        "support_menu": "💙 Soutenir le projet (don)\n\nChoisis un pack tasse de cafe pour obtenir des requetes bonus :",
        "support_pack_1": "☕ Une tasse · +50",
        "support_pack_2": "☕☕ Deux tasses · +150",
        "support_pack_3": "☕☕☕ Trois tasses · +300",
        "support_custom_button": "💰 Montant perso",
        "support_custom": "💡 Le flux montant perso arrive ensuite. Pour l'instant, utilise les packs tasse de cafe.",
        "support_bonus_activated": "✅ Bonus activé : +{bonus} requêtes jusqu'au {bonus_until}.",
        "support_payment_pending": "⏳ Ta demande a été envoyée à l'auteur du bot. Tu recevras un message ici dès qu'il l'aura approuvée.",
        "support_request_auto": "⏳ Ta demande a été envoyée à l'auteur du bot. Sans réponse d'ici {minutes} min, les requêtes supplémentaires sont ajoutées automatiquement : renvoie simplement ta page.",
        "support_request_rejected": "❌ Ta demande de requêtes supplémentaires n'a pas été approuvée. De nouvelles requêtes gratuites arrivent à minuit UTC.",
        "precost_prompt": "⚠️ Ce fichier peut consommer environ {cost} requetes selon sa taille/type. Continuer ?",
        "precost_continue_button": "✅ Continuer",
        "precost_cancel_button": "✖️ Annuler",
        "precost_cancelled": "Annule. Le traitement du fichier n'a pas demarre.",
        "limits_status": "📊 Limites\n\nGratuites aujourd'hui : {free_left}/{free_total}\nRequêtes bonus : {bonus_left}\nBonus valable jusqu'au : {bonus_until}",
        "limit_reached": "⚠️ Les requêtes gratuites d'aujourd'hui sont épuisées (limite : {free_total} par jour). De nouvelles arrivent à minuit UTC.",
        "limit_not_enough": "⚠️ Ce fichier demande {cost} requêtes. Disponibles aujourd'hui : {left}. La photo d'une page compte pour une requête.",
        "limit_more_hint": "Besoin de plus aujourd'hui ? Appuie sur le bouton ci-dessous. La demande est envoyée à l'auteur du bot ; il n'y a rien à payer.",
        "limit_more_button": "➕ Demander plus de requêtes",
        "mission_intro": "☕ Financer l'accessibilité\n\nYonchee a été créé pour aider les personnes qui ont du mal à lire. Le nom est lié à Ivan (Yonchee) : dans sa jeunesse, sa vue s'est fortement dégradée, et c'est de là qu'est née l'idée de ce produit.",
        # Audio-only: the brand is spelled the way the French voice should say it.
        "mission_short_audio": "Yontchi aide les personnes qui ont du mal à lire : il transforme les photos et les fichiers PDF en messages vocaux, directement dans Telegram.",
        "onboarding_start_button": "🚀 Commencer",
        "onboarding_listen_button": "🔊 Écouter la mission",
        "onboarding_started": "Parfait. Envoie une photo ou un PDF, et je transformerai le texte en message vocal.",
        "mission_audio_error": "Je n'ai pas pu générer l'audio de la mission pour le moment. Réessaie un peu plus tard.",
        "lang_name": "Français",
        "interface_menu": "🌐 Choisis la langue de mes messages et de mes boutons. La langue dans laquelle je lis les documents se règle à part : /language.",
        "interface_hint": "🌐 La langue de mes messages et de mes boutons : /interface.",
        "limits_hint": "🆓 Combien de requêtes il te reste aujourd'hui : /limits.",
        "interface_auto_button": "Automatique, comme dans Telegram",
        "interface_current": "{lang} — actuellement",
        "interface_set": "✅ Langue de l'interface : {lang}.",
        "interface_auto_set": "✅ L'interface suit de nouveau la langue de ton Telegram. Maintenant : {lang}.",
        "cmd_help": "Comment utiliser le bot",
        "cmd_language": "Langue de l'audio",
        "cmd_interface": "Langue de l'interface",
        "cmd_feedback": "Envoyer un retour",
    },
    "pl": {
        "welcome": "👋 Witaj w bocie Yonchee Text2Speech!",
        "help": (
            "Wyślij mi pliki PDF lub zdjęcia (JPG, PNG, TIFF, BMP, WebP, do 17 MB i 500 stron).\n"
            "Wyodrębnię tekst i odeślę go jako wiadomość głosową!\n\n"
            "⏱ Jeśli bot nie był używany przez jakiś czas, pierwsza odpowiedź może zająć do minuty (wybudzanie)."
        ),
        "unsupported_file": "❌ Nieobsługiwany typ pliku lub plik zbyt duży. Wyślij plik PDF, JPEG, PNG, TIFF, BMP lub WebP (maks. 17 MB).",
        "processing": "⏳ Przetwarzam plik i generuję audio, poczekaj...",
        "no_text": "Nie znaleziono tekstu w dokumencie.",
        "synthesis_error": "Wystąpił wewnętrzny błąd podczas syntezy mowy. Spróbuj ponownie później.",
        "playback_tip": "Wskazówka: dotknij oznaczenia 1x przy audio, aby zmienić prędkość odtwarzania.",
        "generic_error": "❌ Wystąpił wewnętrzny błąd podczas przetwarzania żądania. Spróbuj ponownie później.",
        "analyzing": "🔎 Odczytuję dokument…",
        "detected_lang": "🔎 Wykryty język: {lang}.",
        "generating_audio": "⏳ Generuję audio…",
        "choose_language": "🔊 W jakim języku jest tekst? Wybierz poniżej:",
        "detected_choice": "✅ {lang} — wykryto",
        "using_default": "🗣 Używam zapisanego języka: {lang}.",
        "language_menu": "🌐 Wybierz domyślny język audio. Zawsze będę go używać. Wybierz „Wykrywanie automatyczne”, aby wrócić do trybu automatycznego.",
        "auto_button": "🔄 Wykrywanie automatyczne",
        "default_set": "✅ Ustawiono domyślny język: {lang}.",
        "default_auto": "✅ Włączono automatyczne wykrywanie — wykryję język każdego dokumentu.",
        "lang_hint": "🌐 Domyślnie wykrywam język dokumentu automatycznie. Jeśli się pomylę, lub aby zawsze używać konkretnego języka, naciśnij /language.",
        "start_free_quota": "🆓 Każdego dnia masz {free_total} darmowych zapytań. Stan sprawdzisz w każdej chwili przez /limits.",
        "bot_description": "Wyślij zdjęcie lub PDF, a przeczytam tekst na głos jako wiadomość głosową. Język wykrywam automatycznie — lub ustaw go przez /language. Stworzony, by pomagać osobom słabowidzącym.",
        "bot_short_description": "Zdjęcie/PDF → wiadomość głosowa. Automatyczne wykrywanie języka. Pomaga osobom słabowidzącym.",
        "feedback_prompt": "📝 Napisz swoją opinię w następnej wiadomości — przekażę ją. (Możesz też użyć /feedback twój tekst.)",
        "feedback_thanks": "🙏 Dziękujemy za opinię!",
        "support_menu": "💙 Wesprzyj projekt (darowizna)\n\nWybierz pakiet kawa, aby otrzymac bonusowe zapytania:",
        "support_pack_1": "☕ Jedna kawa · +50",
        "support_pack_2": "☕☕ Dwie kawy · +150",
        "support_pack_3": "☕☕☕ Trzy kawy · +300",
        "support_custom_button": "💰 Wlasna kwota",
        "support_custom": "💡 Scenariusz wlasnej kwoty bedzie nastepnym krokiem. Na razie uzyj pakietow kawa.",
        "support_bonus_activated": "✅ Bonus aktywowany: +{bonus} zapytań do {bonus_until}.",
        "support_payment_pending": "⏳ Prośba została wysłana do autora bota. Gdy ją zatwierdzi, dostaniesz tutaj wiadomość.",
        "support_request_auto": "⏳ Prośba została wysłana do autora bota. Jeśli w ciągu {minutes} min nie będzie odpowiedzi, dodatkowe zapytania zostaną dodane automatycznie: po prostu wyślij stronę jeszcze raz.",
        "support_request_rejected": "❌ Prośba o więcej zapytań nie została zatwierdzona. Nowe darmowe zapytania pojawią się o północy UTC.",
        "precost_prompt": "⚠️ Ten plik moze zuzyc okolo {cost} zapytan przez rozmiar/typ. Kontynuowac?",
        "precost_continue_button": "✅ Kontynuuj",
        "precost_cancel_button": "✖️ Anuluj",
        "precost_cancelled": "Anulowano. Przetwarzanie pliku nie zostalo uruchomione.",
        "limits_status": "📊 Limity\n\nDarmowe dziś: {free_left}/{free_total}\nZapytania bonusowe: {bonus_left}\nBonus ważny do: {bonus_until}",
        "limit_reached": "⚠️ Darmowe zapytania na dziś zostały wykorzystane (limit: {free_total} dziennie). Nowe pojawią się o północy UTC.",
        "limit_not_enough": "⚠️ Ten plik wymaga zapytań: {cost}. Dostępne dziś: {left}. Zdjęcie jednej strony to jedno zapytanie.",
        "limit_more_hint": "Potrzebujesz więcej już dziś? Naciśnij przycisk poniżej. Prośba trafi do autora bota; nic nie trzeba płacić.",
        "limit_more_button": "➕ Poproś o więcej zapytań",
        "mission_intro": "☕ Finansowanie dostępności\n\nYonchee powstał, aby pomagać osobom, którym trudno jest czytać. Nazwa wiąże się z Iwanem (Yonchee): w młodości jego wzrok znacznie się pogorszył i to stało się punktem wyjścia dla pomysłu na ten produkt.",
        # Audio-only: the brand is spelled the way the Polish voice should say it.
        "mission_short_audio": "Jonczi pomaga osobom, którym trudno jest czytać: zamienia zdjęcia i pliki PDF w wiadomości głosowe bezpośrednio w Telegramie.",
        "onboarding_start_button": "🚀 Zacznij",
        "onboarding_listen_button": "🔊 Posłuchaj o misji",
        "onboarding_started": "Świetnie. Wyślij zdjęcie lub plik PDF, a zamienię tekst w wiadomość głosową.",
        "mission_audio_error": "Nie udało się teraz wygenerować nagrania o misji. Spróbuj ponownie za chwilę.",
        "lang_name": "Polski",
        "interface_menu": "🌐 Wybierz język moich wiadomości i przycisków. Język, w którym czytam dokumenty, ustawia się osobno: /language.",
        "interface_hint": "🌐 Język moich wiadomości i przycisków: /interface.",
        "limits_hint": "🆓 Ile zapytań zostało ci na dziś: /limits.",
        "interface_auto_button": "Automatycznie, jak w Telegramie",
        "interface_current": "{lang} — obecnie",
        "interface_set": "✅ Język interfejsu: {lang}.",
        "interface_auto_set": "✅ Interfejs znów podąża za językiem twojego Telegrama. Teraz: {lang}.",
        "cmd_help": "Jak korzystać z bota",
        "cmd_language": "Język audio",
        "cmd_interface": "Język interfejsu",
        "cmd_feedback": "Wyślij opinię",
    },
    "pt": {
        "welcome": "👋 Bem-vindo ao bot Yonchee Text2Speech!",
        "help": (
            "Envie-me PDFs ou imagens (JPG, PNG, TIFF, BMP, WebP, até 17 MB e 500 páginas).\n"
            "Vou extrair o texto e enviá-lo a você como mensagem de voz!\n\n"
            "⏱ Se o bot não for usado há algum tempo, a primeira resposta pode levar até um minuto para acordar."
        ),
        "unsupported_file": "❌ Tipo de arquivo não suportado ou arquivo muito grande. Envie um arquivo PDF, JPEG, PNG, TIFF, BMP ou WebP (máx. 17 MB).",
        "processing": "⏳ Processando seu arquivo e gerando o áudio, aguarde...",
        "no_text": "Nenhum texto encontrado no documento.",
        "synthesis_error": "Ocorreu um erro interno durante a síntese de voz. Tente novamente mais tarde.",
        "playback_tip": "Dica: toque no selo 1x do áudio para alterar a velocidade de reprodução.",
        "generic_error": "❌ Ocorreu um erro interno ao processar sua solicitação. Tente novamente mais tarde.",
        "analyzing": "🔎 Lendo o documento…",
        "detected_lang": "🔎 Idioma detectado: {lang}.",
        "generating_audio": "⏳ Gerando o áudio…",
        "choose_language": "🔊 Em que idioma está o texto? Escolha abaixo:",
        "detected_choice": "✅ {lang} — detectado",
        "using_default": "🗣 Usando o seu idioma salvo: {lang}.",
        "language_menu": "🌐 Escolha um idioma padrão para o áudio. Vou usá-lo sempre. Escolha «Detecção automática» para voltar ao modo automático.",
        "auto_button": "🔄 Detecção automática",
        "default_set": "✅ Idioma padrão definido: {lang}.",
        "default_auto": "✅ Detecção automática ativada — vou detectar o idioma de cada documento.",
        "lang_hint": "🌐 Por padrão, detecto o idioma do documento automaticamente. Se eu errar, ou para usar sempre um idioma específico, toque em /language.",
        "start_free_quota": "🆓 Você tem {free_total} pedidos grátis por dia. Veja seu saldo quando quiser com /limits.",
        "bot_description": "Envie uma foto ou PDF e eu leio o texto em voz alta como mensagem de voz. Detecto o idioma automaticamente — ou defina com /language. Feito para ajudar pessoas com baixa visão.",
        "bot_short_description": "Foto/PDF → mensagem de voz. Detecção automática de idioma. Ajuda pessoas com baixa visão.",
        "feedback_prompt": "📝 Escreva seu comentário na próxima mensagem — vou repassá-lo. (Você também pode usar /feedback seu texto.)",
        "feedback_thanks": "🙏 Obrigado pelo seu comentário!",
        "support_menu": "💙 Apoiar o projeto (doar)\n\nEscolha um pacote tipo xicara de cafe para receber pedidos bonus:",
        "support_pack_1": "☕ Uma xicara · +50",
        "support_pack_2": "☕☕ Duas xicaras · +150",
        "support_pack_3": "☕☕☕ Tres xicaras · +300",
        "support_custom_button": "💰 Valor proprio",
        "support_custom": "💡 O fluxo de valor proprio sera o proximo passo. Por enquanto use os pacotes de xicara de cafe.",
        "support_bonus_activated": "✅ Bônus ativado: +{bonus} pedidos até {bonus_until}.",
        "support_payment_pending": "⏳ Seu pedido foi enviado ao autor do bot. Você receberá uma mensagem aqui quando ele aprovar.",
        "support_request_auto": "⏳ Seu pedido foi enviado ao autor do bot. Se não houver resposta em {minutes} min, os pedidos extras são adicionados automaticamente: é só enviar a página de novo.",
        "support_request_rejected": "❌ Sua solicitação de mais pedidos não foi aprovada. Novos pedidos grátis chegam à meia-noite UTC.",
        "precost_prompt": "⚠️ Este arquivo pode consumir cerca de {cost} pedidos por tamanho/tipo. Continuar?",
        "precost_continue_button": "✅ Continuar",
        "precost_cancel_button": "✖️ Cancelar",
        "precost_cancelled": "Cancelado. O processamento do arquivo nao foi iniciado.",
        "limits_status": "📊 Limites\n\nGrátis hoje: {free_left}/{free_total}\nPedidos bônus: {bonus_left}\nBônus válido até: {bonus_until}",
        "limit_reached": "⚠️ Os pedidos grátis de hoje acabaram (limite: {free_total} por dia). Novos pedidos chegam à meia-noite UTC.",
        "limit_not_enough": "⚠️ Este arquivo precisa de {cost} pedidos. Disponíveis hoje: {left}. A foto de uma página gasta um pedido.",
        "limit_more_hint": "Precisa de mais ainda hoje? Toque no botão abaixo. O pedido vai para o autor do bot; não é preciso pagar nada.",
        "limit_more_button": "➕ Solicitar mais pedidos",
        "mission_intro": "☕ Financiar a acessibilidade\n\nO Yonchee foi criado para ajudar pessoas que têm dificuldade para ler. O nome está ligado a Ivan (Yonchee): na juventude, a visão dele piorou muito, e esse foi o ponto de partida para a ideia deste produto.",
        # Audio-only: the brand is spelled the way the Portuguese voice should say it.
        "mission_short_audio": "Iontchi ajuda pessoas que têm dificuldade para ler: transforma fotos e arquivos PDF em mensagens de voz dentro do Telegram.",
        "onboarding_start_button": "🚀 Começar",
        "onboarding_listen_button": "🔊 Ouvir a missão",
        "onboarding_started": "Ótimo. Envie uma foto ou um PDF, e eu transformo o texto em mensagem de voz.",
        "mission_audio_error": "Não consegui gerar o áudio da missão agora. Tente de novo daqui a pouco.",
        "lang_name": "Português",
        "interface_menu": "🌐 Escolha o idioma das minhas mensagens e botões. O idioma em que leio os documentos é definido à parte: /language.",
        "interface_hint": "🌐 O idioma das minhas mensagens e botões: /interface.",
        "limits_hint": "🆓 Quantos pedidos você ainda tem hoje: /limits.",
        "interface_auto_button": "Automático, como no Telegram",
        "interface_current": "{lang} — atual",
        "interface_set": "✅ Idioma da interface: {lang}.",
        "interface_auto_set": "✅ A interface volta a seguir o idioma do seu Telegram. Agora: {lang}.",
        "cmd_help": "Como usar o bot",
        "cmd_language": "Idioma do áudio",
        "cmd_interface": "Idioma da interface",
        "cmd_feedback": "Enviar comentário",
    },
}
DEFAULT_UI_LANG = "en"


def _two_letters(code) -> str:
    return str(code or "")[:2].lower()


def _pick_ui_lang(saved, tg) -> str:
    """The language the person chose, then the one of their Telegram, then
    English. A code with no texts falls through to the next."""
    for code in (saved, tg):
        code = _two_letters(code)
        if code in MESSAGES:
            return code
    return DEFAULT_UI_LANG


def _stored_ui_lang(row: dict, fallback: str) -> str:
    """The language for a message that goes out without an update from the
    person it goes to (the timer, the admin's Approve). Their row knows better
    than what the closure or the button carried: they may have chosen another
    language since. An empty row, which a failed read also is, says nothing."""
    saved, tg = row.get("ui_lang"), row.get("tg_lang")
    if saved or tg:
        return _pick_ui_lang(saved, tg)
    return _pick_ui_lang(None, fallback)


def _tg_code(language_code) -> str:
    """The two letters of a Telegram language_code, or "" when it names none."""
    code = _two_letters(language_code)
    return code if len(code) == 2 and code.isalpha() else ""


# What is known of each person: (explicit choice or "", last known Telegram
# language or ""). Not the resolved language: the update in hand may say another
# one, and it wins over what was seen before. t() is synchronous and called all
# over the handlers, so the store is read for the language once per update
# (_note_ui_lang) and not in every call.
_ui_langs = {}
_UI_LANGS_MAX = 4096


def _remember_ui_lang(user_id, chosen: str, tg: str) -> None:
    _ui_langs.pop(user_id, None)        # an active person moves to the young end
    while len(_ui_langs) >= _UI_LANGS_MAX:
        _ui_langs.pop(next(iter(_ui_langs)))
    _ui_langs[user_id] = (chosen, tg)


def resolve_ui_lang(update: Update) -> str:
    """The interface language of the person behind this update: their choice,
    else the language_code of this update, else the last one known for them,
    else English."""
    user = update.effective_user
    if not user:
        return DEFAULT_UI_LANG
    chosen, known_tg = _ui_langs.get(user.id, ("", ""))
    return _pick_ui_lang(chosen, _tg_code(user.language_code) or known_tg)


def t(update: Update, key: str, **kwargs) -> str:
    """Return the localized UI string for `key` in the user's interface language,
    falling back to English. kwargs are applied via str.format if provided."""
    lang = resolve_ui_lang(update)
    msg = MESSAGES.get(lang, MESSAGES[DEFAULT_UI_LANG]).get(key) or MESSAGES[DEFAULT_UI_LANG][key]
    return msg.format(**kwargs) if kwargs else msg


def t_lang(lang: str, key: str, **kwargs) -> str:
    """Resolve a localized string by language code directly."""
    code = (lang or "")[:2].lower()
    msg = MESSAGES.get(code, MESSAGES[DEFAULT_UI_LANG]).get(key) or MESSAGES[DEFAULT_UI_LANG][key]
    return msg.format(**kwargs) if kwargs else msg

DOCUMENT_INTELLIGENCE_ENDPOINT = os.environ["AZURE_FORM_RECOGNIZER_ENDPOINT"]
DOCUMENT_INTELLIGENCE_KEY = os.environ["AZURE_FORM_RECOGNIZER_KEY"]
SPEECH_API_KEY = os.environ["AZURE_SPEECH_API_KEY"]
# Optional key of a free-tier (F0) Speech resource in the same region. When it is
# set the bot asks that resource first, see synthesize_with_tier.
SPEECH_FREE_API_KEY = os.environ.get("AZURE_SPEECH_FREE_API_KEY", "").strip()
SPEECH_REGION = os.environ["AZURE_REGION"]
TELEGRAM_API_TOKEN = os.environ["TELEGRAM_API_TOKEN"]
WEBHOOK_URL = os.environ.get("WEBHOOK_URL", "").rstrip("/")
WEBHOOK_SECRET = os.environ.get("WEBHOOK_SECRET", "")
BOT_ENV = os.environ.get("BOT_ENV", "local")
AZURE_STORAGE_CONNECTION_STRING = os.environ.get("AZURE_STORAGE_CONNECTION_STRING", "")
ADMIN_USER_IDS = {x.strip() for x in os.environ.get("ADMIN_USER_IDS", "").split(",") if x.strip()}
# User IDs that bypass all daily/bonus limits (e.g. owner, testers). Admins are unlimited too.
UNLIMITED_USER_IDS = {x.strip() for x in os.environ.get("UNLIMITED_USER_IDS", "").split(",") if x.strip()}
OCR_FALLBACK = os.environ.get("OCR_FALLBACK", "llm").strip().lower()  # llm (default) | off
# Claude vision is the fallback OCR: it reads what Azure Read can't (Georgian,
# Armenian, a column Read drops). Without ANTHROPIC_API_KEY the fallback yields
# no text; there is no on-box OCR engine.
# Why Sonnet 5.6: on 26 Georgian and Armenian pages (qa/bench_engines.py,
# 2026-12-29) it invented no words. gpt-4.1-mini, the fallback before it, wrote
# fluent text that was not on the page, and Haiku 5.5 rephrased dense small print.
ANTHROPIC_API_KEY = os.environ.get("ANTHROPIC_API_KEY", "").strip()
LLM_OCR_MODEL = os.environ.get("LLM_OCR_MODEL", "claude-sonnet-5-6").strip()
LLM_OCR_MAX_PDF_PAGES = int(os.environ.get("LLM_OCR_MAX_PDF_PAGES", "10"))
# Output cap for the transcription. Measured with Sonnet 5.6: a 1200-character
# Georgian page took about 950 output tokens and a 2800-character
# English+Georgian page about 1650, thinking included, so 3000 a page is roomy.
# The cap is there so that a runaway answer (a model repeating itself) cannot
# hold a request for minutes.
LLM_OCR_MAX_TOKENS_PER_PAGE = 3000
# The model always thinks before it answers, and thinking counts toward the cap.
LLM_OCR_THINKING_ROOM = 3000
# A long PDF is read a few pages at a call, so that every page keeps its full
# share of the cap and one bad answer does not cost the whole document.
LLM_OCR_PAGES_PER_CALL = 5
# If the model declines a page for safety reasons, the API re-runs the request
# on another Claude model inside the same call (a beta feature, hence the name).
LLM_OCR_FALLBACK_BETA = "server-side-fallback-2026-07-01"
# The API takes at most 5 MB an image and 32 MB a request, both counted after
# base64 encoding, which adds a third. 2 MB an image keeps a 10-page PDF inside.
LLM_IMAGE_MAX_BYTES = 2_000_000
LLM_IMAGE_MAX_SIDE = 8000   # the API rejects an image longer than this on a side
SUPPORT_PAYMENT_MODE = os.environ.get("SUPPORT_PAYMENT_MODE", "admin_stub").strip().lower()  # instant | admin_stub


def _is_admin(update) -> bool:
    """True only for ADMIN_USER_IDS, and only in a private (DM) chat.

    Fail-closed: returns False when ADMIN_USER_IDS is unset, when there's no
    effective user (e.g. channel posts), or when the action happens anywhere
    other than the admin's own private chat — so admin replies (which may list
    granted user IDs) can never surface in a group the bot was added to.
    """
    user = update.effective_user
    chat = update.effective_chat
    if not ADMIN_USER_IDS or user is None or chat is None:
        return False
    if chat.type != "private":
        return False
    return str(user.id) in ADMIN_USER_IDS


def _is_unlimited(user_id) -> bool:
    """True for IDs in UNLIMITED_USER_IDS (and any admin) — bypasses all quota limits."""
    uid = str(user_id)
    return uid in UNLIMITED_USER_IDS or uid in ADMIN_USER_IDS


# Bounded de-dupe of Telegram update_ids. With webhook + scale-to-zero, a cold start
# (half a minute or more) makes Telegram time out and re-deliver the same update several times; once
# the container is warm all the retries arrive and would each be processed. We drop any
# update_id we've already handled in this process.
_seen_update_ids = deque(maxlen=2048)
_seen_update_set = set()


async def _dedupe_update(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    upd_id = getattr(update, "update_id", None)
    if upd_id is None:
        return
    if upd_id in _seen_update_set:
        logger.info(f"Dropping duplicate update_id={upd_id}")
        raise ApplicationHandlerStop
    if len(_seen_update_ids) == _seen_update_ids.maxlen:
        _seen_update_set.discard(_seen_update_ids[0])  # evicted by the append below
    _seen_update_ids.append(upd_id)
    _seen_update_set.add(upd_id)


def _note_ui_lang(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Find out, once per update, which language this person's interface is in."""
    user = update.effective_user
    if user is None:
        return
    tg = _tg_code(user.language_code)
    started = time.monotonic()
    row = user_store.get_user_quick(user.id) or {}
    if not user_store.last_read_ok and time.monotonic() - started < RETRY_READ_UNDER_SECONDS:
        # One 500 or 503 is final for a read, and a fresh container remembers
        # nothing: the person would hear Telegram's language over their choice.
        # A read that was slow to fail is not made again: everything waits.
        row = user_store.get_user_quick(user.id) or {}
    took = time.monotonic() - started
    if took >= SLOW_READ_SECONDS:
        # Every handler waited for this. The person sees the same pause when
        # Telegram is slow, and nothing else in the log tells the two apart.
        logger.warning(f"The read ahead of the handlers took {took:.1f} s")
    if not user_store.last_read_ok:
        # Unknown is not "nothing chosen": what this process learned earlier
        # stays, and nothing is written on an answer that did not come.
        return
    chosen = str(row.get("ui_lang") or "")
    if chosen not in MESSAGES:
        chosen = ""
    _remember_ui_lang(user.id, chosen, tg or str(row.get("tg_lang") or ""))
    # Only on a change: this runs on every update. A guessed language goes here
    # and never into ui_lang, or it would turn into a choice nobody made.
    if tg and tg != str(row.get("tg_lang") or ""):
        user_store.set_tg_lang(user.id, tg)
    _heal_chat_menu(update, context, resolve_ui_lang(update), chosen, str(row.get("menu_sig") or ""))


async def _before_update(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Everything that runs ahead of the handlers. One function, because
    python-telegram-bot lets only one handler of a group take an update: a
    second TypeHandler in group -1 would never run."""
    await _dedupe_update(update, context)   # first: a duplicate does not touch the store
    try:
        _note_ui_lang(update, context)
    except Exception as ex:
        # The language is worth less than the page the person is waiting for.
        logger.error(f"The interface language could not be noted: {ex!r}")


async def _answer_callback(query, *args, **kwargs) -> None:
    """Take the loading mark off a pressed button. Never raises.

    Telegram refuses this answer once the tap is some seconds old ("Query is
    too old"), and a tap that had to wake the container up is always that old.
    The refusal used to be raised in the first line of every button handler, so
    such a tap did nothing at all: the owner pressed Approve on dev on
    2026-12-31 and got neither the bonus nor a word. The answer is a courtesy
    to the Telegram client; the work of the handler does not depend on it."""
    try:
        await query.answer(*args, **kwargs)
    except Exception as ex:
        logger.info(f"The answer to a button tap was not accepted, the tap is handled anyway: {ex!r}")


# While the container wakes up a button shows nothing for half a minute, so
# people tap it again, and every tap arrives as its own update. Three taps on
# Approve gave the bonus three times, and three taps on "ask for more" put three
# requests into the admin's chat. The request that waits is kept in the person's
# row of the store (see _stored_request): it is the truth about what may still
# be approved, also after a restart. This dict only remembers, inside one
# process, which verdict an admin's message already carries.
_closed_requests = {}       # (chat id, message id) -> the verdict written into that message


def _request_key(query):
    """The admin's message that a tap belongs to, or None when Telegram gave none."""
    message = getattr(query, "message", None)
    key = (getattr(getattr(message, "chat", None), "id", None), getattr(message, "message_id", None))
    return None if key[1] is None else key


def _remember_closed_request(key, verdict: str) -> None:
    if key is None:
        return
    while len(_closed_requests) >= 512:
        _closed_requests.pop(next(iter(_closed_requests)))
    _closed_requests[key] = verdict


def _stored_bonus(user_id) -> int:
    return _to_int((user_store.get_user(user_id) or {}).get("bonus_credits"), 0)


async def _on_error(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    """The last net: an exception that no handler caught.

    Without it the library only writes the exception to the log and the person
    gets silence, which a blind listener cannot tell from a bot that is still
    working. They are told that something went wrong."""
    # As text, like the other error lines: the telemetry keeps a text line among
    # the traces, where `prod_stats errors` looks. The library's own line about
    # such an exception never left the container log, so the report said "no
    # errors" on the day two taps were lost on prod (2026-12-23).
    error = getattr(context, "error", None)
    if isinstance(error, BadRequest) and "not modified" in str(error).lower():
        # A repeated tap asked to edit a message into the text it already has.
        # The first tap did the work; "internal error" here would be false.
        logger.info(f"A repeated tap changed nothing: {error!r}")
        return
    trace = "".join(traceback.format_exception(type(error), error, error.__traceback__)) if error else ""
    logger.error(f"A handler failed with an exception nobody caught: {error!r}\n{trace}".rstrip())
    chat = getattr(update, "effective_chat", None)
    if chat is None or getattr(update, "effective_user", None) is None:
        return
    if getattr(update, "edited_message", None) is not None:
        return      # the person corrected an old message and is not waiting for an answer
    try:
        await context.bot.send_message(chat.id, t(update, "generic_error"))
    except Exception as ex:
        logger.warning(f"The person could not be told about the error: {ex!r}")


def log_usage(user_id: int, status: str, reason: str = None, language: str = None,
              ocr_pages: int = None, tts_chars: int = None, file_type: str = None,
              file_size_kb: int = None, duration_ms: int = None,
              cost_credits: int = None, ocr_engine: str = None,
              rescue_reason: str = None, voices: int = None, queue_ms: int = None,
              media_group: bool = None, speech_tier: str = None) -> None:
    """Emit a structured usage record to App Insights (lands in the traces table).

    Every record carries `status` (success|failure); failures also carry `reason`.
    Optional fields are omitted when None so the dashboard only sees real values.

    ocr_engine (read|llm) and rescue_reason say which engine produced the text and
    why the LLM was asked: without them a trigger that sent most pages to the LLM
    went unnoticed for six months. voices is how many TTS voices read the page,
    queue_ms how long the message waited before we started (cold start, or an
    earlier update still in work), and media_group marks a photo sent in an album.
    speech_tier (free|paid|fallback) is the Speech resource that made the audio,
    see synthesize_with_tier: everything but "free" is what the month costs, and
    "fallback" counts the requests that the free resource refused. Two cases
    carry no tier: the paid resource raised an error after the free one refused,
    and the short onboarding audio, which writes no usage record at all. The
    container log has the line "The free Speech resource failed" for both.
    """
    dims = {
        "bot_env": BOT_ENV,
        "event_type": "file_processed",
        "status": status,
        "user_id": user_id,
    }
    optional = {
        "reason": reason,
        "language": language,
        "ocr_pages": ocr_pages,
        "tts_chars": tts_chars,
        "file_type": file_type,
        "file_size_kb": file_size_kb,
        "duration_ms": duration_ms,
        "cost_credits": cost_credits,
        "ocr_engine": ocr_engine,
        "rescue_reason": rescue_reason,
        "voices": voices,
        "queue_ms": queue_ms,
        "media_group": media_group,
        "speech_tier": speech_tier,
    }
    dims.update({k: v for k, v in optional.items() if v is not None})
    logger.info("UsageMetrics", extra={"custom_dimensions": dims})


def log_feedback(user_id: int, ui_lang: str, text: str) -> None:
    """Emit a feedback event to App Insights (searchable in traces / the workbook)."""
    logger.info("UserFeedback", extra={"custom_dimensions": {
        "bot_env": BOT_ENV,
        "event_type": "feedback",
        "user_id": user_id,
        "language": ui_lang or "",
        "feedback": (text or "")[:1000],
    }})


def log_growth_event(user_id: int, event_type: str, source: str = None) -> None:
    """Emit growth/attribution events (e.g. /start deep-link source)."""
    dims = {
        "bot_env": BOT_ENV,
        "event_type": event_type,
        "user_id": user_id,
    }
    if source:
        dims["source"] = source[:100]
    logger.info("GrowthMetrics", extra={"custom_dimensions": dims})


def classify_file_type(mime_type: str) -> str:
    if mime_type == "application/pdf":
        return "pdf"
    if mime_type and mime_type.startswith("image/"):
        return "image"
    return "other"

doc_client = DocumentIntelligenceClient(
    endpoint=DOCUMENT_INTELLIGENCE_ENDPOINT,
    credential=AzureKeyCredential(DOCUMENT_INTELLIGENCE_KEY)
)
def _make_speech_config(key: str) -> SpeechConfig:
    config = SpeechConfig(subscription=key, region=SPEECH_REGION)
    # Telegram voice messages are Ogg/Opus, and Azure can produce exactly that.
    # Without this line the SDK returned 16 kHz PCM (telephone band) that we then
    # re-encoded with ffmpeg: the neural voices lost their upper half and
    # listeners heard it.
    config.set_speech_synthesis_output_format(
        SpeechSynthesisOutputFormat.Ogg48Khz16BitMonoOpus)
    return config


# The paid (S0) resource. It has no monthly ceiling, so it is the one that must
# always work.
speech_config = _make_speech_config(SPEECH_API_KEY)
# The free (F0) resource: 0.5 million characters a month and 20 requests a
# minute, then it refuses requests until the month ends. It is asked first, and
# the paid resource reads the page when it refuses.
free_speech_config = _make_speech_config(SPEECH_FREE_API_KEY) if SPEECH_FREE_API_KEY else None
# After the free resource failed where the paid one succeeded, leave it alone for
# this long: with the month's allowance used up, every page would otherwise
# first wait for a refusal.
FREE_SPEECH_PAUSE_S = 600
_free_speech_paused_until = 0.0     # time.monotonic()


# --- User preference store (Azure Table Storage, with in-memory fallback) ---
# Persists each user's pinned default language and recently-used languages so the
# bot can skip the menu on repeat use. Falls back to an in-memory dict when no
# connection string is configured (local dev) — the bot still works, just without
# cross-restart memory.
USER_TABLE_NAME = "users"
FEEDBACK_TABLE_NAME = "feedback"
STORE_PARTITION = BOT_ENV or "user"  # isolate dev/prod data within one shared table
MAX_RECENT_LANGS = 3
FREE_DAILY_LIMIT = max(1, int(os.environ.get("FREE_DAILY_LIMIT", "10")))
# How long a pending /feedback prompt stays "armed" (survives scale-to-zero / replica
# switch via storage). Beyond this, a stray text message won't be captured as feedback.
FEEDBACK_WAIT_WINDOW_SEC = 3600


class _MemoryStore:
    last_read_ok = True

    def __init__(self):
        self._d = {}
        self._fb = []

    def get_user(self, user_id):
        return dict(self._d.get(user_id, {}))

    def get_user_quick(self, user_id):
        return self.get_user(user_id)

    def set_quota_state(self, user_id, quota_day, daily_used, bonus_credits, bonus_until):
        u = self._d.setdefault(user_id, {})
        u["quota_day"] = quota_day or ""
        u["daily_used"] = str(max(0, int(daily_used or 0)))
        u["bonus_credits"] = str(max(0, int(bonus_credits or 0)))
        u["bonus_until"] = bonus_until or ""

    def set_request(self, user_id, pack, at, auto, msgs):
        u = self._d.setdefault(user_id, {})
        u["req_pack"] = pack or ""
        u["req_at"] = str(int(at or 0))
        u["req_auto"] = "1" if auto else ""
        u["req_msgs"] = msgs or ""

    def set_auto_approved(self, user_id, at):
        self._d.setdefault(user_id, {})["auto_at"] = str(int(at or 0))

    def set_unlimited(self, user_id, on):
        u = self._d.setdefault(user_id, {})
        if on:
            u["unlimited"] = "1"
        else:
            u.pop("unlimited", None)

    def list_unlimited_users(self):
        return [str(uid) for uid, u in self._d.items() if str(u.get("unlimited") or "") == "1"]

    def set_ui_lang(self, user_id, code):
        self._d.setdefault(user_id, {})["ui_lang"] = code or ""

    def set_tg_lang(self, user_id, code):
        self._d.setdefault(user_id, {})["tg_lang"] = code or ""

    def set_menu_sig(self, user_id, sig):
        self._d.setdefault(user_id, {})["menu_sig"] = sig or ""

    def set_default_lang(self, user_id, locale2):
        u = self._d.setdefault(user_id, {})
        if locale2:
            u["default_lang"] = locale2
        else:
            u.pop("default_lang", None)

    def add_recent_lang(self, user_id, locale2):
        u = self._d.setdefault(user_id, {})
        recent = [x for x in u.get("recent", "").split(",") if x]
        recent = [locale2] + [x for x in recent if x != locale2]
        u["recent"] = ",".join(recent[:MAX_RECENT_LANGS])

    def set_awaiting_feedback(self, user_id, on):
        u = self._d.setdefault(user_id, {})
        if on:
            u["awaiting_fb"] = int(time.time())
        else:
            u.pop("awaiting_fb", None)

    def add_feedback(self, user_id, username, ui_lang, text):
        self._fb.append({"user_id": str(user_id), "username": username or "",
                         "ui_lang": ui_lang or "", "text": text, "created": int(time.time() * 1000)})

    def list_recent_feedback(self, limit=10):
        return list(reversed(self._fb))[:limit]


# The limits of the calls that must not hold the bot: the read ahead of every
# handler and the writes of the language and the menu (get_user_quick,
# _upsert_quick). They all run on the event-loop thread. Measured with
# azure-data-tables 12.5.0 and azure-core 1.41.0 against a storage that accepts
# the connection and does not answer: by default a read makes 4 attempts with
# (300, 300) s timeouts, about 1205 s, during which the bot does nothing at all,
# and a write makes one of 300 s. With these a read makes 2 attempts and a write
# one. A storage that accepts the connection at once costs a read 10 s at worst;
# one attempt may also spend almost 3 s connecting and then 5 s waiting, so the
# very worst is about 16 s for a read and 8 s for a write. Three things that
# look like a limit and are not: get_entity(timeout=5) does nothing; options
# given to get_table_client(...) are ignored; options on
# from_connection_string(...) would also hit create_table_if_not_exists, and one
# slow answer at a cold start would leave the process on the in-memory store.
# Not for a write that gives or takes a bonus: a write the client gave up on can
# still land after the read-back said "not there", and the bonus would then be
# given twice.
# An answer with an error status is not tried again: a 429 or 503 may name its
# own waiting time (Retry-After), and the retry would sleep for as long as the
# server says, on the thread that everything waits for.
QUICK_CALL_LIMITS = {
    "connection_timeout": 3, "read_timeout": 5,
    "retry_total": 1, "retry_connect": 1, "retry_read": 1, "retry_status": 0,
}
SLOW_READ_SECONDS = 1.0     # such a read is written to the log (_note_ui_lang)
RETRY_READ_UNDER_SECONDS = 1.0  # a read that failed faster than this is made once more


class _TableStore:
    """Users in one table (PartitionKey=env, RowKey=user_id); feedback in another."""
    def __init__(self, connection_string):
        from azure.data.tables import TableServiceClient
        svc = TableServiceClient.from_connection_string(connection_string)
        svc.create_table_if_not_exists(USER_TABLE_NAME)
        svc.create_table_if_not_exists(FEEDBACK_TABLE_NAME)
        self._client = svc.get_table_client(USER_TABLE_NAME)
        self._fb_client = svc.get_table_client(FEEDBACK_TABLE_NAME)

    # False after a get_user that failed: the empty answer then means "unknown",
    # not "no such row". Whoever gives or refuses a bonus on that answer must check.
    last_read_ok = True

    def get_user(self, user_id):
        return self._read_user(user_id)

    def get_user_quick(self, user_id):
        """get_user for the reads that everything else waits behind; it gives up
        early (QUICK_CALL_LIMITS), and last_read_ok says so."""
        return self._read_user(user_id, **QUICK_CALL_LIMITS)

    def _read_user(self, user_id, **options):
        from azure.core.exceptions import ResourceNotFoundError
        self.last_read_ok = True
        try:
            e = self._client.get_entity(STORE_PARTITION, str(user_id), **options)
            return {"default_lang": e.get("default_lang") or "", "recent": e.get("recent") or "",
                    "awaiting_fb": e.get("awaiting_fb") or 0,
                    "quota_day": e.get("quota_day") or "",
                    "daily_used": e.get("daily_used") or "0",
                    "bonus_credits": e.get("bonus_credits") or "0",
                    "bonus_until": e.get("bonus_until") or "",
                    "unlimited": e.get("unlimited") or "",
                    "req_pack": e.get("req_pack") or "", "req_at": e.get("req_at") or "0",
                    "req_auto": e.get("req_auto") or "", "req_msgs": e.get("req_msgs") or "",
                    "auto_at": e.get("auto_at") or "0",
                    "ui_lang": e.get("ui_lang") or "", "tg_lang": e.get("tg_lang") or "",
                    "menu_sig": e.get("menu_sig") or ""}
        except ResourceNotFoundError:
            return {}
        except Exception as ex:
            logger.warning(f"user_store.get_user failed: {ex!r}")
            self.last_read_ok = False
            return {}

    def _upsert(self, user_id, **fields):
        self._write(user_id, fields)

    def _upsert_quick(self, user_id, **fields):
        """_upsert for the language and the menu, which give nobody a bonus: it
        gives up early (QUICK_CALL_LIMITS)."""
        self._write(user_id, fields, **QUICK_CALL_LIMITS)

    def _write(self, user_id, fields, **options):
        entity = {"PartitionKey": STORE_PARTITION, "RowKey": str(user_id)}
        entity.update(fields)
        try:
            self._client.upsert_entity(entity, **options)  # default mode merges fields
        except Exception as ex:
            logger.warning(f"user_store.upsert failed: {ex!r}")

    def set_ui_lang(self, user_id, code):
        self._upsert_quick(user_id, ui_lang=code or "")

    def set_tg_lang(self, user_id, code):
        self._upsert_quick(user_id, tg_lang=code or "")

    def set_menu_sig(self, user_id, sig):
        self._upsert_quick(user_id, menu_sig=sig or "")

    def set_default_lang(self, user_id, locale2):
        self._upsert(user_id, default_lang=locale2 or "")

    def add_recent_lang(self, user_id, locale2):
        u = self.get_user(user_id)
        recent = [x for x in u.get("recent", "").split(",") if x]
        recent = [locale2] + [x for x in recent if x != locale2]
        self._upsert(user_id, recent=",".join(recent[:MAX_RECENT_LANGS]))

    def set_quota_state(self, user_id, quota_day, daily_used, bonus_credits, bonus_until):
        self._upsert(
            user_id,
            quota_day=quota_day or "",
            daily_used=str(max(0, int(daily_used or 0))),
            bonus_credits=str(max(0, int(bonus_credits or 0))),
            bonus_until=bonus_until or "",
        )

    def set_awaiting_feedback(self, user_id, on):
        # Persisted so a /feedback prompt survives scale-to-zero and replica switches.
        self._upsert(user_id, awaiting_fb=int(time.time()) if on else 0)

    def set_request(self, user_id, pack, at, auto, msgs):
        self._upsert(user_id, req_pack=pack or "", req_at=str(int(at or 0)),
                     req_auto="1" if auto else "", req_msgs=msgs or "")

    def set_auto_approved(self, user_id, at):
        self._upsert(user_id, auto_at=str(int(at or 0)))

    def set_unlimited(self, user_id, on):
        self._upsert(user_id, unlimited="1" if on else "")

    def list_unlimited_users(self):
        try:
            items = self._client.query_entities(
                f"PartitionKey eq '{STORE_PARTITION}' and unlimited eq '1'")
            return [e.get("RowKey") for e in items]
        except Exception as ex:
            logger.warning(f"list_unlimited_users failed: {ex!r}")
            return []

    def add_feedback(self, user_id, username, ui_lang, text):
        ts = int(time.time() * 1000)
        entity = {
            "PartitionKey": STORE_PARTITION,
            "RowKey": f"{9999999999999 - ts}-{user_id}",  # reverse ts -> newest sorts first
            "user_id": str(user_id),
            "username": username or "",
            "ui_lang": ui_lang or "",
            "text": text,
            # Stored as a string: epoch ms exceeds Int32 and the SDK won't auto-promote
            # to Int64 (it raises), while Int64 reads back as an EntityProperty wrapper.
            # A numeric string sidesteps both and int()s cleanly for stats.
            "created": str(ts),
        }
        try:
            self._fb_client.create_entity(entity)
        except Exception as ex:
            logger.warning(f"add_feedback failed: {ex!r}")

    def list_recent_feedback(self, limit=10):
        try:
            items = list(self._fb_client.query_entities(
                f"PartitionKey eq '{STORE_PARTITION}'", results_per_page=limit))
            items.sort(key=lambda e: e.get("RowKey", ""))
            return items[:limit]
        except Exception as ex:
            logger.warning(f"list_recent_feedback failed: {ex!r}")
            return []


def _build_user_store():
    if not AZURE_STORAGE_CONNECTION_STRING:
        logger.info("No AZURE_STORAGE_CONNECTION_STRING — using in-memory user store.")
        return _MemoryStore()
    try:
        store = _TableStore(AZURE_STORAGE_CONNECTION_STRING)
        logger.info("User store: Azure Table Storage.")
        return store
    except Exception as ex:
        logger.error(f"Table store init failed ({ex!r}); using in-memory store.")
        return _MemoryStore()


user_store = _build_user_store()

# Detected OCR locale (2-letter) -> Azure Neural TTS voice + display name/flag.
# Drives both auto-pick (from OCR language detection) and the manual picker.
VOICE_MAP = {
    # Curated target-market languages (also shown as menu buttons):
    "en": {"lang_code": "en-US", "voice": "en-US-AriaNeural",      "name": "English",    "flag": "🇬🇧"},
    "uk": {"lang_code": "uk-UA", "voice": "uk-UA-PolinaNeural",    "name": "Українська", "flag": "🇺🇦"},
    "ru": {"lang_code": "ru-RU", "voice": "ru-RU-DmitryNeural",    "name": "Русский",    "flag": "🇷🇺"},
    "es": {"lang_code": "es-ES", "voice": "es-ES-ElviraNeural",    "name": "Español",    "flag": "🇪🇸"},
    "de": {"lang_code": "de-DE", "voice": "de-DE-KatjaNeural",     "name": "Deutsch",    "flag": "🇩🇪"},
    "fr": {"lang_code": "fr-FR", "voice": "fr-FR-DeniseNeural",    "name": "Français",   "flag": "🇫🇷"},
    "pl": {"lang_code": "pl-PL", "voice": "pl-PL-AgnieszkaNeural", "name": "Polski",     "flag": "🇵🇱"},
    "pt": {"lang_code": "pt-PT", "voice": "pt-PT-RaquelNeural",    "name": "Português",  "flag": "🇵🇹"},
    "it": {"lang_code": "it-IT", "voice": "it-IT-ElsaNeural",      "name": "Italiano",   "flag": "🇮🇹"},
    "nl": {"lang_code": "nl-NL", "voice": "nl-NL-ColetteNeural",   "name": "Nederlands", "flag": "🇳🇱"},
    "tr": {"lang_code": "tr-TR", "voice": "tr-TR-EmelNeural",      "name": "Türkçe",     "flag": "🇹🇷"},
    "kk": {"lang_code": "kk-KZ", "voice": "kk-KZ-AigulNeural",     "name": "Қазақша",    "flag": "🇰🇿"},
    # Extra languages reachable via auto-detect (not shown in the manual menu):
    "ar": {"lang_code": "ar-EG", "voice": "ar-EG-SalmaNeural",     "name": "العربية",    "flag": "🇪🇬"},
    "cs": {"lang_code": "cs-CZ", "voice": "cs-CZ-VlastaNeural",    "name": "Čeština",    "flag": "🇨🇿"},
    "da": {"lang_code": "da-DK", "voice": "da-DK-ChristelNeural",  "name": "Dansk",      "flag": "🇩🇰"},
    "el": {"lang_code": "el-GR", "voice": "el-GR-AthinaNeural",    "name": "Ελληνικά",   "flag": "🇬🇷"},
    "fi": {"lang_code": "fi-FI", "voice": "fi-FI-SelmaNeural",     "name": "Suomi",      "flag": "🇫🇮"},
    "he": {"lang_code": "he-IL", "voice": "he-IL-HilaNeural",      "name": "עברית",      "flag": "🇮🇱"},
    "hi": {"lang_code": "hi-IN", "voice": "hi-IN-SwaraNeural",     "name": "हिन्दी",      "flag": "🇮🇳"},
    "hu": {"lang_code": "hu-HU", "voice": "hu-HU-NoemiNeural",     "name": "Magyar",     "flag": "🇭🇺"},
    "id": {"lang_code": "id-ID", "voice": "id-ID-GadisNeural",     "name": "Indonesia",  "flag": "🇮🇩"},
    "ja": {"lang_code": "ja-JP", "voice": "ja-JP-NanamiNeural",    "name": "日本語",      "flag": "🇯🇵"},
    "ko": {"lang_code": "ko-KR", "voice": "ko-KR-SunHiNeural",     "name": "한국어",      "flag": "🇰🇷"},
    "ro": {"lang_code": "ro-RO", "voice": "ro-RO-AlinaNeural",     "name": "Română",     "flag": "🇷🇴"},
    "sv": {"lang_code": "sv-SE", "voice": "sv-SE-SofieNeural",     "name": "Svenska",    "flag": "🇸🇪"},
    "th": {"lang_code": "th-TH", "voice": "th-TH-PremwadeeNeural", "name": "ไทย",        "flag": "🇹🇭"},
    "vi": {"lang_code": "vi-VN", "voice": "vi-VN-HoaiMyNeural",    "name": "Tiếng Việt", "flag": "🇻🇳"},
    "zh": {"lang_code": "zh-CN", "voice": "zh-CN-XiaoxiaoNeural",  "name": "中文",        "flag": "🇨🇳"},
    "ka": {"lang_code": "ka-GE", "voice": "ka-GE-EkaNeural",       "name": "ქართული",   "flag": "🇬🇪"},
    "hy": {"lang_code": "hy-AM", "voice": "hy-AM-AnahitNeural",    "name": "Հայերեն",   "flag": "🇦🇲"},
}

# Unicode script ranges that map 1:1 to a language. Used to infer the content
# language directly from the OCR text, which is far more reliable than Azure's
# per-line guess for these distinct alphabets (e.g. Georgian was misread as Thai).
SCRIPT_RANGES = [
    ("ka", ((0x10A0, 0x10FF),)),                       # Georgian
    ("hy", ((0x0530, 0x058F),)),                       # Armenian
    ("el", ((0x0370, 0x03FF), (0x1F00, 0x1FFF))),      # Greek
    ("he", ((0x0590, 0x05FF),)),                       # Hebrew
    ("th", ((0x0E00, 0x0E7F),)),                       # Thai
    ("hi", ((0x0900, 0x097F),)),                       # Devanagari
    ("ko", ((0xAC00, 0xD7A3), (0x1100, 0x11FF))),      # Hangul
    ("ja", ((0x3040, 0x30FF),)),                        # Japanese kana
    ("han", ((0x4E00, 0x9FFF),)),                      # CJK Han (zh, or ja if kana present)
]

# Languages shown as buttons in the manual picker (target markets). Auto-detect
# can still pick any language in VOICE_MAP beyond this list.
MENU_LANGS = ["en", "uk", "ru", "es", "de", "fr", "pl", "pt", "it", "nl", "tr", "kk", "ka", "hy"]

# When a user has pinned one of these languages, we pass it to Azure Read as a
# `locale` hint, which helps recognition on degraded images (e.g. it stops badly-
# photographed Cyrillic from being read as Latin). Restricted to locales the qa
# harness confirmed Azure Read handles well: Kazakh ('kk') is excluded because the
# hint made it *worse* (read as Khmer), and ka/hy go through the fallback OCR
# engine, so a Read locale never applies to them.
OCR_LOCALE_HINT_LANGS = {"en", "uk", "ru", "es", "de", "fr", "pl", "pt", "it", "nl", "tr"}

# Auto-proceed to synthesis only when detection is at least this confident and
# the dominant language covers at least this fraction of the text; else we ask.
AUTO_DETECT_MIN_CONFIDENCE = 0.6
AUTO_DETECT_MIN_COVERAGE = 0.6
PRECOST_CONFIRM_MIN_COST = max(2, int(os.environ.get("PRECOST_CONFIRM_MIN_COST", "2")))

# Dev support packages (mock accrual now; real billing via Telegram Stars next).
SUPPORT_PACKS = {
    "coffee1": {"bonus": 50, "days": 30},
    "coffee2": {"bonus": 150, "days": 30},
    "coffee3": {"bonus": 300, "days": 30},
}


def detect_dominant_language(result):
    """Aggregate AnalyzeResult.languages into a single dominant language.

    Returns (locale2, confidence, coverage):
    - locale2: 2-letter code (e.g. 'fr') or None if detection is unavailable
    - confidence: text-length-weighted mean confidence for that language
    - coverage: fraction of detected text that is in that language
    """
    langs = getattr(result, "languages", None) or []
    weighted_conf = defaultdict(float)
    length = defaultdict(float)
    total = 0.0
    for lang in langs:
        locale2 = ((lang.locale or "")[:2]).lower()
        if not locale2:
            continue
        span_len = float(sum((s.length or 0) for s in (lang.spans or []))) or 1.0
        conf = float(lang.confidence or 0.0)
        weighted_conf[locale2] += span_len * conf
        length[locale2] += span_len
        total += span_len
    if not length or total <= 0:
        return None, 0.0, 0.0
    best = max(length, key=lambda k: length[k])
    confidence = weighted_conf[best] / length[best] if length[best] else 0.0
    coverage = length[best] / total
    return best, confidence, coverage


def _script_shares(text):
    """Share of alphabetic characters in each distinct-alphabet script (Georgian,
    Armenian, Greek, ...), keyed by language code. (share, total_letters)."""
    counts = defaultdict(int)
    letters = 0
    for ch in text:
        if not ch.isalpha():
            continue
        letters += 1
        o = ord(ch)
        for lang, ranges in SCRIPT_RANGES:
            if any(lo <= o <= hi for lo, hi in ranges):
                counts[lang] += 1
                break
    if letters == 0:
        return {}, 0
    # CJK Han is shared: Japanese if any kana is present, otherwise Chinese.
    if counts.get("han"):
        if counts.get("ja"):
            counts["ja"] += counts.pop("han")
        else:
            counts["zh"] = counts.pop("han")
    return {lang: cnt / letters for lang, cnt in counts.items()}, letters


def detect_script_language(text):
    """Infer language from the dominant Unicode script of the OCR text.

    Reliable for scripts that map 1:1 to a language (Georgian, Armenian, Greek,
    Hebrew, Thai, Devanagari, Hangul, Japanese kana). Returns a 2-letter code,
    or None for shared scripts (Latin/Cyrillic/Arabic) where the script can't
    distinguish the language — those defer to Azure's language detection.
    """
    shares, letters = _script_shares(text)
    if not shares:
        return None
    best = max(shares, key=shares.get)
    if shares[best] >= 0.5:
        return best
    return None


def _has_hidden_distinct_script(text, dominant):
    """True if a meaningful share of the text is in a distinct-alphabet script
    (Georgian, Armenian, ...) other than the dominant language — even when it
    didn't win the 50% majority needed for detect_script_language to override,
    and even when Azure's per-line language tagger never assigned it a
    language at all. Untagged spans silently inherit the surrounding
    language in build_language_segments, which hides exactly this case (e.g. a
    Georgian+English side-by-side contract where Azure tagged ~97% 'en' and
    left the Georgian column untagged)."""
    shares, _ = _script_shares(text)
    return any(lang != dominant and share >= MULTI_LANG_MIN_SHARE
               for lang, share in shares.items())


_SCRIPT_RANGE_LANGS = {lang for lang, _ in SCRIPT_RANGES} | {"zh"}


def _segment_script_matches(locale2, text):
    """True unless locale2 is a distinct-alphabet language (Georgian, Thai,
    Korean, ...) whose own script doesn't actually appear in this segment's
    text — i.e. Azure's per-line tag is provably wrong for its own claimed
    alphabet. Shared-script languages (Latin/Cyrillic, no SCRIPT_RANGES entry)
    always pass: there's no independent script signal to check them against,
    and that's exactly where real multilingual pages (kk+ru+en, etc.) live."""
    if locale2 not in _SCRIPT_RANGE_LANGS:
        return True
    return detect_script_language(text) == locale2


# A secondary language must cover at least this share of the page before we treat
# it as genuinely multilingual (and read each part with its own voice). Below this,
# a stray foreign word or a mis-tagged span is folded into the dominant language.
MULTI_LANG_MIN_SHARE = 0.15


def build_language_segments(result, dominant):
    """Turn Azure's per-span language detection into ordered (locale2, text)
    segments so a multilingual page (e.g. Russian prose with French quotes) can be
    read with the right voice per span instead of one voice for everything.

    Returns None for the common monolingual page — the caller then uses the
    single-voice path unchanged. Only languages with a TTS voice are honored;
    untagged gaps inherit the surrounding language so a block isn't split by a
    separator. Every character of result.content is preserved.
    """
    raw = _raw_language_segments(result, dominant)
    return _tidy_segments(raw, dominant) if raw else None


def _raw_language_segments(result, dominant):
    """Azure's language tags as ordered (locale2, text) runs, exactly as tagged, or
    None when the page has one tagged language or no second language of at least
    MULTI_LANG_MIN_SHARE (so a lone small mis-tagged span on an otherwise
    monolingual page is not looked at: one glitch is not worth an LLM call).
    Kept apart from _tidy_segments because, once a page is multilingual,
    _rescue_reason must see every tag before any is folded away: a span tagged
    Thai without Thai letters is the evidence that Azure could not read it."""
    content = getattr(result, "content", None) or ""
    langs = getattr(result, "languages", None) or []
    n = len(content)
    if not n or not dominant:
        return None
    owner = [None] * n
    share = defaultdict(int)
    for lang in langs:
        loc = ((getattr(lang, "locale", "") or "")[:2]).lower()
        if loc not in VOICE_MAP:
            continue
        for s in (getattr(lang, "spans", None) or []):
            off = max(0, s.offset or 0)
            end = min(n, off + (s.length or 0))
            for i in range(off, end):
                if owner[i] is None:
                    owner[i] = loc
                    share[loc] += 1
    # Untagged chars (whitespace/punctuation between runs) inherit the preceding
    # language; a leading gap takes the dominant one.
    last = dominant
    for i in range(n):
        if owner[i] is None:
            owner[i] = last
        else:
            last = owner[i]
    if len({*owner}) < 2:
        return None
    if not any(loc != dominant and share.get(loc, 0) >= MULTI_LANG_MIN_SHARE * n
               for loc in set(owner)):
        return None
    segments = []
    start = 0
    for i in range(1, n + 1):
        if i == n or owner[i] != owner[start]:
            segments.append((owner[start], content[start:i]))
            start = i
    return segments


# Letters that exist in only one of the two alphabets. Russian and Ukrainian share
# the rest, so a language tag on a short Cyrillic span is a guess — Azure's
# per-line tagger and the LLM both make it — and the wrong guess reads Ukrainian
# text with the Russian voice (or the reverse), which sounds like broken speech.
_UK_ONLY_LETTERS = frozenset("іїєґІЇЄҐ")
_RU_ONLY_LETTERS = frozenset("ыэъёЫЭЪЁ")
# Kazakh and Belarusian write і next to ы and э. With their own letters in the
# text, the two sets above say nothing about Russian vs Ukrainian.
_OTHER_CYRILLIC_LETTERS = frozenset("ўЎәӘғҒқҚңҢөӨұҰүҮһҺ")


# How dense the telling letters must be. Running Ukrainian text has about 6% of
# them and Russian about 2%; a street name or a quotation in the other language
# brings one or two letters and far less than this.
_UK_MIN_DENSITY = 0.015
_RU_MIN_DENSITY = 0.007
# Telling letters needed to overrule Azure on the language of a whole page.
_CYRILLIC_FLIP_MIN_LETTERS = 5


def _cyrillic_letters(text):
    """(uk, ru): how many letters unique to each alphabet the text has."""
    return (sum(ch in _UK_ONLY_LETTERS for ch in text),
            sum(ch in _RU_ONLY_LETTERS for ch in text))


def _cyrillic_evidence(text):
    """'uk' or 'ru' when the letters unique to one alphabet clearly settle which
    language a Cyrillic text is in, else None: too few such letters (one or two
    are a name, not a language), a close count, or another Cyrillic language."""
    if any(ch in _OTHER_CYRILLIC_LETTERS for ch in text):
        return None
    letters = sum(ch.isalpha() for ch in text)
    uk, ru = _cyrillic_letters(text)
    if uk >= 2 and uk > 2 * ru and uk >= _UK_MIN_DENSITY * letters:
        return "uk"
    if ru >= 2 and ru > 2 * uk and ru >= _RU_MIN_DENSITY * letters:
        return "ru"
    return None


def _settle_cyrillic_dominant(result, locale2, conf, coverage):
    """Azure's page language, corrected between Russian and Ukrainian by the letters.

    Azure tags language line by line and mixes the two up, sometimes for most of
    a page. Every ru/uk span is re-read by its letters, and spans whose letters
    don't tell go with the page. Azure's own choice stands unless the letters
    are clearly against it: the other language must hold a real share of the
    text, twice what backs Azure's choice, on several telling letters — a
    Russian page with a Ukrainian address must stay Russian. Without the
    correction a Ukrainian page tagged 60% Russian would be read by the Russian
    voice from start to end, or fall to the language menu.
    Returns (locale2, conf, coverage) with coverage recomputed the same way."""
    if locale2 not in ("ru", "uk"):
        return locale2, conf, coverage
    content = getattr(result, "content", None) or ""
    chars = defaultdict(int)          # "?" = a ru/uk span whose letters don't tell
    telling = defaultdict(int)        # telling letters behind each decided language
    for lang in getattr(result, "languages", None) or []:
        loc = ((getattr(lang, "locale", "") or "")[:2]).lower()
        for span in (getattr(lang, "spans", None) or []):
            off, length = max(0, span.offset or 0), span.length or 0
            if loc in ("ru", "uk"):
                text = content[off:off + length]
                loc_now = _cyrillic_evidence(text) or "?"
                if loc_now != "?":
                    uk, ru = _cyrillic_letters(text)
                    telling[loc_now] += uk if loc_now == "uk" else ru
            else:
                loc_now = loc
            chars[loc_now] += length
    total = sum(chars.values())
    if not total:
        return locale2, conf, coverage
    other = "uk" if locale2 == "ru" else "ru"
    pair = chars["ru"] + chars["uk"] + chars["?"]
    settled = locale2
    if (chars[other] >= 0.2 * pair and chars[other] > 2 * chars[locale2]
            and telling[other] >= _CYRILLIC_FLIP_MIN_LETTERS):
        settled = other
    return settled, conf, (chars[settled] + chars["?"]) / total


# Languages in VOICE_MAP written in Cyrillic. Everything that is neither here nor
# in SCRIPT_RANGES (nor Arabic) is written in Latin.
_CYRILLIC_LANGS = frozenset({"ru", "uk", "kk"})


def _script_family(locale2):
    """The alphabet a language is written in: a voice can read aloud a span in
    another language of its own alphabet, but not text in a foreign one."""
    if locale2 in _SCRIPT_RANGE_LANGS:
        return locale2
    if locale2 in _CYRILLIC_LANGS:
        return "cyrillic"
    if locale2 == "ar":
        return "arabic"
    return "latin"


def _tidy_segments(segments, dominant, joiner=""):
    """Decide which language switches on a page are worth a change of voice.

    - A span tagged ru or uk follows its letters when they tell (see
      _cyrillic_evidence); when they don't, it stays with the page's main
      language instead of switching voices on a guess.
    - A language that covers less than MULTI_LANG_MIN_SHARE of the page gets no
      speaker of its own when another voice on the page reads the same alphabet:
      a stray foreign word or a mis-tagged line goes to that voice. A short span
      in an alphabet no other voice on the page can read (Georgian inside an
      English page, a Latin name inside a Georgian one) keeps its own voice.
    Returns ordered (locale2, text) with neighbours merged, or None when one
    language is left — the caller then reads the page with a single voice.
    No text is dropped."""
    settled = []
    for loc, text in segments:
        if loc in ("ru", "uk"):
            loc = _cyrillic_evidence(text) or (dominant if dominant in ("ru", "uk") else loc)
        settled.append((loc, text))

    totals = defaultdict(int)
    for loc, text in settled:
        totals[loc] += len(text.strip())
    whole = sum(totals.values())
    if not whole:
        return None
    if dominant not in totals:
        dominant = max(totals, key=totals.get)
    kept = {loc for loc in totals
            if loc == dominant or totals[loc] >= MULTI_LANG_MIN_SHARE * whole}

    def voice_for(loc):
        if loc in kept:
            return loc
        same_alphabet = [k for k in kept if _script_family(k) == _script_family(loc)]
        if not same_alphabet:
            return loc
        return dominant if dominant in same_alphabet else max(same_alphabet, key=totals.get)

    merged = []
    for loc, text in settled:
        loc = voice_for(loc)
        if merged and merged[-1][0] == loc:
            merged[-1] = (loc, merged[-1][1] + joiner + text)
        else:
            merged.append((loc, text))
    merged = [(loc, text) for loc, text in merged if text.strip()]
    return merged if len({loc for loc, _ in merged}) > 1 else None


# --- Fallback OCR for languages Azure Read can't extract (e.g. Georgian) ---
FALLBACK_LANGS = {"ka", "hy"}        # routed to the fallback OCR engine


def _llm_ocr_configured():
    return bool(ANTHROPIC_API_KEY)


def _img_mime(data: bytes):
    """An image's MIME type from its magic bytes, or None when it is not one of
    the four types the vision model takes (JPEG, PNG, WebP, GIF)."""
    if data[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    return None


def _flatten_image(img):
    """An 8-bit RGB copy of a Pillow image: transparency goes onto white (a
    plain convert turns it black, and black text with it), 16-bit greys are
    scaled down (a plain convert clips them to white)."""
    from PIL import Image
    if img.mode.startswith("I"):
        img = img.point(lambda p: p * (1 / 256)).convert("L")
    if img.mode in ("RGBA", "LA", "PA") or (img.mode == "P" and "transparency" in img.info):
        img = img.convert("RGBA")
        page = Image.new("RGB", img.size, (255, 255, 255))
        page.paste(img, mask=img.getchannel("A"))
        return page
    return img.convert("RGB")


def _image_for_llm(data: bytes):
    """(bytes, mime) the vision model accepts. A JPEG, PNG, WebP or GIF that is
    upright and within the size limits goes as it is. Anything else (a TIFF or
    BMP, a photo that only its EXIF tag turns upright, a file too large) is
    turned upright and re-encoded as JPEG, a fifth smaller at each step until
    it fits (or is down to 800 px, where a page stops being readable anyway)."""
    import io
    from PIL import Image, ImageOps
    mime = _img_mime(data)
    img = Image.open(io.BytesIO(data))
    if (mime and len(data) <= LLM_IMAGE_MAX_BYTES and max(img.size) <= LLM_IMAGE_MAX_SIDE
            and img.getexif().get(0x0112, 1) == 1):
        return data, mime
    img = _flatten_image(ImageOps.exif_transpose(img))
    side, quality = 3000, 90
    while True:
        img.thumbnail((side, side))
        buf = io.BytesIO()
        img.save(buf, "JPEG", quality=quality)
        if buf.tell() <= LLM_IMAGE_MAX_BYTES or side <= 800:
            return buf.getvalue(), "image/jpeg"
        side, quality = int(side * 0.8), max(70, quality - 5)


def _llm_pages(file_path, file_type):
    """The page images (bytes) of a file for the vision model, at most
    LLM_OCR_MAX_PDF_PAGES of them. A TIFF can hold several pages."""
    if file_type == "pdf":
        return _pdf_to_png_bytes(file_path, LLM_OCR_MAX_PDF_PAGES)
    with open(file_path, "rb") as f:
        data = f.read()
    if _img_mime(data):
        return [data]
    import io
    from PIL import Image
    img = Image.open(io.BytesIO(data))
    frames = getattr(img, "n_frames", 1)
    if frames <= 1:
        return [data]
    pages = []
    for i in range(min(frames, LLM_OCR_MAX_PDF_PAGES)):
        img.seek(i)
        buf = io.BytesIO()
        _flatten_image(img.copy()).save(buf, "PNG")
        pages.append(buf.getvalue())
    return pages


def _pdf_to_png_bytes(file_path, max_pages):
    """Rasterize a PDF to PNG page images via PyMuPDF (no poppler dependency)."""
    import fitz  # PyMuPDF
    zoom = 200 / 72  # ~200 DPI is plenty for OCR
    mat = fitz.Matrix(zoom, zoom)
    out = []
    doc = fitz.open(file_path)
    try:
        for page in doc[:max_pages]:
            out.append(page.get_pixmap(matrix=mat).tobytes("png"))
    finally:
        doc.close()
    return out


# --- Detecting text Azure Read silently dropped (unreadable scripts) ---
# Azure prebuilt-read omits text in scripts it can't read (Georgian/Armenian)
# with NO trace in the result when the page also has a readable language — a
# bilingual Georgian+English contract comes back as clean, confident English.
# The only signal is in the pixels: text the OCR never covered with a word box.
#
# What counts as "text" matters. The first version counted every dark pixel, so
# on real phone photos a carpet under the page, a thumb, shadows and table rules
# all read as "unread text": 7 of 10 real photos crossed the threshold and the
# LLM engine replaced a correct Azure Read result on most prod requests (found
# 2026-12-28, see qa/ink_bench.py). The scan now works on a grid of cells and
# counts a cell as unread text only when it is on the same sheet of paper as the
# recognized words and is built like lines of text.
UNREAD_INK_MIN_FRACTION = 0.20  # share of the page's text cells left unread that means dropped text.
                                # Calibrated 2026-12-28 with qa/ink_bench.py: pages Azure read in
                                # full score 0.00-0.07 (10 real phone photos, 14 clean pages), a page
                                # with a dropped Georgian column scores 0.24-0.46 (clean scan, rotated,
                                # shadowed, shrunk, on a dark surface).
_INK_SCAN_MAX_DIM = 1600        # downscale longest side before scanning (scale-invariant)
_INK_MASK_DILATE = 7            # grow recognized boxes a few px to absorb anti-aliasing
_INK_SCAN_DPI = 150             # PDF rasterization DPI for the scan
_INK_CELL = 32                  # grid cell, px at scan scale: about one and a half text lines
_INK_BG_RADIUS = 24             # neighbourhood for the local background, px at scan scale
INK_LOCAL_CONTRAST = 0.80       # a pixel is ink when darker than this share of its
                                # neighbourhood (a fixed darkness level counted whole shadows
                                # as ink, and a fixed difference lost text lying in a shadow)
_INK_MIN_DIFF = 12              # ...and by at least this much, so noise in the dark is not ink
INK_PAPER_MIN_RATIO = 0.80      # a cell is paper when at least this bright vs cells with words.
                                # One level for the whole sheet on purpose: following the
                                # brightness cell to cell (to cross shadows) leaked from the
                                # paper into a carpet on real photos.
INK_CELL_MIN_INK = 0.03         # below this share of ink a cell is blank paper or a stray rule
# Lines of text leave ink-free strips between them; weave, halftone and photos
# don't, and a lone table rule leaves almost nothing but such strips.
INK_BLANK_STRIPS_MIN = 0.15
INK_BLANK_STRIPS_MAX = 0.80
INK_WORD_CELL_MIN = 0.20        # share of a cell under word boxes that makes it "read"
INK_UNREAD_MIN_CELLS = 12       # ignore a few stray cells (a stamp, a page number)


def _ink_scan_eligible(file_type, ocr_pages):
    """Only scan images and PDFs small enough that the LLM could rescue them
    anyway — a huge PDF is almost always digital text Azure read in full."""
    if file_type != "pdf":
        return True
    return bool(ocr_pages) and ocr_pages <= LLM_OCR_MAX_PDF_PAGES


def _ink_scan_pages(file_path, file_type):
    """Yield (grayscale PIL image, page_index) for each page to scan."""
    from PIL import Image
    if file_type == "pdf":
        import fitz
        doc = fitz.open(file_path)
        try:
            for i in range(doc.page_count):
                pm = doc.load_page(i).get_pixmap(dpi=_INK_SCAN_DPI)
                img = Image.frombytes(
                    "RGB" if pm.n >= 3 else "L", (pm.width, pm.height), pm.samples)
                yield img.convert("L"), i
        finally:
            doc.close()
    else:
        yield Image.open(file_path).convert("L"), 0


def _page_text_cells(img, page):
    """(unread, read): how many grid cells of one page hold text Azure Read left
    without a word box, and how many hold recognized words.

    A cell is unread text when all of this holds:
    - it sits on the same sheet as the recognized words: about as bright as their
      cells and reachable from them through such cells (a carpet, a desk or a
      hand next to the page is neither);
    - it has ink, measured against the local background, so a shadow lying
      across the paper is not ink;
    - the ink is arranged in lines: some strips across the cell, along either
      axis because photos come rotated, are free of ink.
    Pillow only, no numpy: the per-cell numbers come from box-filter resizes."""
    from PIL import Image, ImageDraw, ImageFilter, ImageChops
    scale = min(1.0, _INK_SCAN_MAX_DIM / max(img.size))
    if scale < 1.0:
        img = img.resize((max(1, int(img.size[0] * scale)),
                          max(1, int(img.size[1] * scale))))
    W, H = img.size
    cols, rows = max(1, round(W / _INK_CELL)), max(1, round(H / _INK_CELL))
    sx = W / (page.width or W)
    sy = H / (page.height or H)

    words = Image.new("L", (W, H), 0)
    draw = ImageDraw.Draw(words)
    for w in (getattr(page, "words", None) or []):
        poly = w.polygon or []
        if len(poly) < 6:
            continue
        draw.polygon([(poly[i] * sx, poly[i + 1] * sy)
                      for i in range(0, len(poly), 2)], fill=255)
    words = words.filter(ImageFilter.MaxFilter(_INK_MASK_DILATE))

    background = img.filter(ImageFilter.BoxBlur(_INK_BG_RADIUS))
    darker = ImageChops.subtract(
        background.point(lambda p: int(p * INK_LOCAL_CONTRAST)), img).point(
        lambda p: 255 if p > 0 else 0)
    clearly = ImageChops.subtract(background, img).point(
        lambda p: 255 if p >= _INK_MIN_DIFF else 0)
    ink = ImageChops.multiply(darker, clearly)

    def cells(im):
        return list(im.resize((cols, rows), Image.BOX).getdata())

    def blank_strips(strips):
        # One stray pixel in a strip (JPEG speckle) must not make it "inked".
        free = strips.point(lambda p: 255 if p < 12 else 0)
        return list(free.resize((cols, rows), Image.BOX).getdata())

    word_share = cells(words)
    ink_share = cells(ink)
    brightness = cells(background)
    blank_rows = blank_strips(ink.resize((cols, H), Image.BOX))
    blank_cols = blank_strips(ink.resize((W, rows), Image.BOX))

    n = cols * rows
    read = [word_share[i] >= INK_WORD_CELL_MIN * 255 for i in range(n)]
    read_count = sum(read)
    if not read_count:
        return 0, 0
    paper_level = sorted(brightness[i] for i in range(n) if read[i])[read_count // 2]
    paper = [brightness[i] >= INK_PAPER_MIN_RATIO * paper_level for i in range(n)]

    # Flood from the cells with words through paper cells: what we reach is the sheet.
    on_sheet = list(read)
    stack = [i for i in range(n) if read[i]]
    while stack:
        i = stack.pop()
        r, c = divmod(i, cols)
        for rr in (r - 1, r, r + 1):
            for cc in (c - 1, c, c + 1):
                if 0 <= rr < rows and 0 <= cc < cols:
                    j = rr * cols + cc
                    if not on_sheet[j] and paper[j]:
                        on_sheet[j] = True
                        stack.append(j)

    unread = 0
    for i in range(n):
        if read[i] or not on_sheet[i] or word_share[i] >= 0.05 * 255:
            continue
        if ink_share[i] < INK_CELL_MIN_INK * 255:
            continue
        strips = max(blank_rows[i], blank_cols[i]) / 255
        if INK_BLANK_STRIPS_MIN <= strips <= INK_BLANK_STRIPS_MAX:
            unread += 1
    return unread, read_count


def _unread_ink_fraction(file_path, file_type, result):
    """Share of a page's text that Azure Read left without a word box, by area:
    unread text cells / all text cells; across pages the worst page wins. High
    only when Azure silently dropped a chunk of the page (a script it can't
    read). Returns 0.0 on any error so a scan failure can never break the OCR flow."""
    try:
        from PIL import Image
        pages = list(result.pages or [])
        worst = 0.0
        for img, idx in _ink_scan_pages(file_path, file_type):
            if idx >= len(pages):
                break
            page = pages[idx]
            # A photo sent as a file can carry an EXIF rotation that Azure applies
            # and Pillow doesn't: when Azure's page is our image turned on its
            # side, turn ours too, or the word boxes land on the wrong pixels.
            if (img.width != img.height and getattr(page, "unit", None) == "pixel"
                    and (round(page.width or 0), round(page.height or 0)) == (img.height, img.width)):
                from PIL import ImageOps
                img = ImageOps.exif_transpose(Image.open(file_path)).convert("L")
            unread, read = _page_text_cells(img, page)
            if unread >= INK_UNREAD_MIN_CELLS:
                worst = max(worst, unread / (unread + read))
        return worst
    except Exception as ex:
        logger.warning(f"unread-ink scan failed: {ex!r}")
        return 0.0


LLM_OCR_PROMPT = (
    "You are a precise OCR engine. Transcribe ALL text in the image(s) exactly as "
    "written. Do not translate, summarize, correct, or add any commentary. "
    "Preserve the natural reading order; for multi-column layouts read the left "
    "column top-to-bottom first, then the next column. Group the transcription "
    "into segments by language. Return ONLY valid JSON of the form "
    '{"segments":[{"lang":"<ISO 639-1 code>","text":"<verbatim text>"}]}. '
    "Start a new segment every time the language changes."
)


def _parse_llm_segments(raw):
    """Parse the model's JSON reply into [(locale2, text)]; tolerant of code fences
    and surrounding prose. Returns [] if nothing parseable is found."""
    import json
    s = (raw or "").strip()
    i, j = s.find("{"), s.rfind("}")
    if i == -1 or j == -1 or j < i:
        return []
    try:
        data = json.loads(s[i:j + 1], strict=False)   # a raw line break inside a text is fine
    except Exception:
        return []
    segs = []
    for item in (data.get("segments") or []):
        loc = str(item.get("lang", "")).strip().lower()[:2]
        txt = item.get("text", "")
        if loc and isinstance(txt, str) and txt.strip():
            segs.append((loc, txt))
    return segs


# The answer must be this JSON and nothing else: the API holds the model to it,
# so an unescaped quote in a company name cannot make a paid answer unreadable.
LLM_OCR_SCHEMA = {
    "type": "object",
    "properties": {"segments": {"type": "array", "items": {
        "type": "object",
        "properties": {"lang": {"type": "string"}, "text": {"type": "string"}},
        "required": ["lang", "text"],
        "additionalProperties": False}}},
    "required": ["segments"],
    "additionalProperties": False,
}


def _llm_ocr_request(pages):
    """The Claude request for a list of page images (bytes)."""
    import base64
    content = []
    for page in pages:
        data, mime = _image_for_llm(page)
        content.append({"type": "image", "source": {
            "type": "base64", "media_type": mime,
            "data": base64.b64encode(data).decode("ascii")}})
    content.append({"type": "text", "text": LLM_OCR_PROMPT})
    return dict(
        model=LLM_OCR_MODEL,
        max_tokens=LLM_OCR_MAX_TOKENS_PER_PAGE * max(1, len(pages)) + LLM_OCR_THINKING_ROOM,
        # Reading a page aloud needs no reasoning: the least thinking the model allows.
        thinking={"type": "adaptive"},
        output_config={"effort": "low",
                       "format": {"type": "json_schema", "schema": LLM_OCR_SCHEMA}},
        messages=[{"role": "user", "content": content}],
    )


def _llm_ocr_call(client, pages):
    """One Claude call for a few page images. Returns [(lang, text)], empty when
    the answer cannot be used."""
    import anthropic
    request = _llm_ocr_request(pages)
    for attempt in (1, 2):
        # Streamed, so a long answer does not hit an HTTP timeout.
        try:
            with client.beta.messages.stream(betas=[LLM_OCR_FALLBACK_BETA], fallbacks="default",
                                             **request) as stream:
                resp = stream.get_final_message()
        except anthropic.BadRequestError as ex:
            # A beta the API no longer knows answers 400. A reading without the
            # refusal safety net is better than no reading, so ask once more
            # without it; a request that is bad in itself fails again here.
            logger.warning(f"LLM OCR: request with refusal fallback rejected ({ex!r}); "
                           f"retrying without it")
            with client.messages.stream(**request) as stream:
                resp = stream.get_final_message()
        logger.info(f"LLM OCR: model={resp.model} stop_reason={resp.stop_reason} "
                    f"pages={len(pages)} input_tokens={resp.usage.input_tokens} "
                    f"output_tokens={resp.usage.output_tokens}")
        if resp.stop_reason == "end_turn":
            # The last text block: after a refusal fallback the model that took
            # over writes its own answer after the first model's unfinished one.
            raw = next((b.text for b in reversed(resp.content) if b.type == "text"), "")
            return _parse_llm_segments(raw)
        # "schema_enforcement_failed": the answer did not fit the JSON; asking
        # again can succeed. "max_tokens": the answer hit the cap (a runaway or
        # an over-long page) and is cut short. "refusal": the model, and any
        # fallback model, declined the page. A cut or declined answer is never
        # used: part of a page read aloud as if it were all of it is worse than
        # falling back to what Azure read.
        if resp.stop_reason != "schema_enforcement_failed" or attempt == 2:
            logger.warning(f"LLM OCR gave no usable text: stop_reason={resp.stop_reason}")
            return []
    return []


def run_llm_ocr(file_path, file_type, locale2):
    """OCR via Claude vision: reads scripts Azure Read can't (Georgian, Armenian,
    ...) and returns language-tagged segments so a mixed page is read with the
    right voice per language. Returns (text, raw_segments), or ('', None) when
    ANTHROPIC_API_KEY isn't set or the call fails."""
    if not _llm_ocr_configured():
        logger.warning("OCR_FALLBACK=llm but ANTHROPIC_API_KEY is not set.")
        return "", None
    try:
        import anthropic
        pages = _llm_pages(file_path, file_type)
        client = anthropic.Anthropic(api_key=ANTHROPIC_API_KEY, timeout=120, max_retries=2)
        segs = []
        for start in range(0, len(pages), LLM_OCR_PAGES_PER_CALL):
            part = _llm_ocr_call(client, pages[start:start + LLM_OCR_PAGES_PER_CALL])
            if not part:
                # All or nothing: a reading with pages missing in the middle
                # would replace Azure's full text without a word about the gap.
                return "", []
            segs.extend(part)
        return "\n\n".join(t for _, t in segs), segs
    except Exception as ex:
        logger.error(f"LLM OCR failed: {ex!r}")
        return "", None


def _segments_from_raw(raw_segments, fallback_lang):
    """Normalize LLM raw segments into (dominant_locale2, segments_or_None).

    Drops empty/voiceless spans, normalizes each like the Azure path, picks the
    language with the most text as dominant, and returns None for `segments` when
    one language is left after _tidy_segments (so the single-voice path is used)."""
    norm = []
    for loc, txt in (raw_segments or []):
        t = normalize_ocr_text(txt or "")
        if t.strip() and loc in VOICE_MAP:
            norm.append((loc, t))
    if not norm:
        return fallback_lang, None
    # The model tags Cyrillic by guess too: let the letters settle ru/uk before
    # picking the main language, so a Ukrainian page it called "ru" is read in
    # Ukrainian.
    norm = [((_cyrillic_evidence(t) or loc) if loc in ("ru", "uk") else loc, t)
            for loc, t in norm]
    totals = defaultdict(int)
    for loc, t in norm:
        totals[loc] += len(t)
    dominant = max(totals, key=totals.get)
    return dominant, _tidy_segments(norm, dominant, joiner="\n\n")


def run_fallback_ocr(file_path, file_type, locale2):
    """Run the LLM OCR engine for an Azure-unsupported language (Georgian/
    Armenian). Returns (text, raw_segments), or ('', None) when the LLM isn't
    configured — the caller then reports no text for that language."""
    if OCR_FALLBACK == "llm" and _llm_ocr_configured():
        return run_llm_ocr(file_path, file_type, locale2)
    return "", None

SUPPORTED_MIME = {
    "image/jpeg", "image/png", "image/tiff", "image/bmp",
    "image/webp", "application/pdf"
}
SUPPORTED_EXTENSIONS = {
    ".jpg", ".jpeg", ".png", ".tif", ".tiff", ".bmp", ".webp", ".pdf"
}
MAX_SIZE = 17 * 1024 * 1024

# --- Util functions ---
def normalize_ocr_text(raw_text: str) -> str:
    text = raw_text.replace('\r\n', '\n').replace('\r', '\n')
    # Join words hyphenated across a line break — but only with letters on both
    # sides, so numeric codes/ranges (e.g. "2.02.05-2020", "10-15") aren't merged
    # into "2.02.052020". A hyphen at a line break next to a digit keeps the
    # hyphen and just drops the break.
    text = re.sub(r'(?<=[^\W\d_])-\s*\n\s*(?=[^\W\d_])', '', text)
    text = re.sub(r'-\s*\n\s*(?=\d)', '-', text)
    text = re.sub(r'(?<!\n)\n(?!\n)', ' ', text)
    text = re.sub(r'\n{3,}', '\n\n', text)
    text = re.sub(r' +', ' ', text)
    def fix_paragraph(p):
        p = p.strip()
        if p and p[-1] not in '.!?…:;':
            return p + '.'
        return p
    return '\n\n'.join([fix_paragraph(p) for p in text.split('\n\n')]).strip()

def escape_ssml(text: str) -> str:
    return html.escape(text)

def is_supported_file(file) -> bool:
    mtype = getattr(file, "mime_type", None)
    file_name = getattr(file, "file_name", None)
    file_size = getattr(file, "file_size", 0)
    is_telegram_photo = hasattr(file, "file_id") and not file_name and (mtype is None or mtype == "image/jpeg")
    if is_telegram_photo:
        mtype = "image/jpeg"
    if not mtype and file_name:
        _, ext = os.path.splitext(file_name.lower())
        if ext == ".jpg" or ext == ".jpeg":
            mtype = "image/jpeg"
        elif ext == ".png":
            mtype = "image/png"
        elif ext in (".tif", ".tiff"):
            mtype = "image/tiff"
        elif ext == ".bmp":
            mtype = "image/bmp"
        elif ext == ".webp":
            mtype = "image/webp"
        elif ext == ".pdf":
            mtype = "application/pdf"
    return (mtype in SUPPORTED_MIME) and (file_size <= MAX_SIZE)

def remove_temp_file(path):
    if path and os.path.exists(path):
        try:
            os.remove(path)
        except Exception as cleanup_exc:
            logger.warning(f"Failed to remove temp file {path}: {cleanup_exc}")
            # Retry once on Windows after a short delay
            if platform.system().lower().startswith("win"):
                time.sleep(0.5)
                try:
                    os.remove(path)
                except Exception as cleanup_exc2:
                    logger.warning(f"[Retry] Failed to remove temp file {path}: {cleanup_exc2}")


def _utc_today() -> str:
    return time.strftime("%Y-%m-%d", time.gmtime())


def _add_days(iso_day: str, days: int) -> str:
    base = datetime.strptime(iso_day, "%Y-%m-%d").date()
    return (base + timedelta(days=max(0, int(days)))).isoformat()


def _to_int(value, default=0):
    try:
        return int(str(value))
    except (TypeError, ValueError):
        return default


def _load_quota(user_id: int):
    """Load and normalize user's quota state, auto-resetting day/expired bonus."""
    raw = user_store.get_user(user_id) or {}
    today = _utc_today()
    quota_day = (raw.get("quota_day") or "").strip()
    daily_used = max(0, _to_int(raw.get("daily_used"), 0))
    bonus_credits = max(0, _to_int(raw.get("bonus_credits"), 0))
    bonus_until = (raw.get("bonus_until") or "").strip()

    changed = False
    if quota_day != today:
        quota_day = today
        daily_used = 0
        changed = True
    if bonus_credits > 0 and bonus_until and bonus_until < today:
        bonus_credits = 0
        bonus_until = ""
        changed = True

    # After a read that failed the row above is empty, which is "unknown" and
    # not "a new day": writing it back would wipe the person's bonus.
    if changed and user_store.last_read_ok:
        try:
            user_store.set_quota_state(user_id, quota_day, daily_used, bonus_credits, bonus_until)
        except Exception as ex:
            logger.warning(f"set_quota_state failed: {ex!r}")

    unlimited = _is_unlimited(user_id) or str(raw.get("unlimited") or "") == "1"
    if unlimited:
        return {
            "quota_day": quota_day,
            "daily_used": daily_used,
            "free_left": "∞",
            "free_total": "∞",
            "bonus_credits": "∞",
            "bonus_until": bonus_until or "-",
            "unlimited": True,
        }

    free_left = max(0, FREE_DAILY_LIMIT - daily_used)
    return {
        "quota_day": quota_day,
        "daily_used": daily_used,
        "free_left": free_left,
        "free_total": FREE_DAILY_LIMIT,
        "bonus_credits": bonus_credits,
        "bonus_until": bonus_until,
        "unlimited": False,
    }


def _consume_quota(user_id: int, cost: int = 1):
    """Spend daily free quota first, then bonus credits. Returns (ok, snapshot)."""
    snap = _load_quota(user_id)
    if cost <= 0 or snap.get("unlimited"):
        return True, snap
    if not user_store.last_read_ok:
        # The store did not answer. The page is read, as it was before, but
        # nothing is written: the counters in the row are not known, and a
        # write would put zeros over the person's bonus.
        return True, snap
    free_left = snap["free_left"]
    bonus = snap["bonus_credits"]

    if free_left + bonus < cost:
        return False, snap

    if free_left >= cost:
        snap["daily_used"] += cost
    else:
        from_free = free_left
        snap["daily_used"] += from_free
        snap["bonus_credits"] = max(0, bonus - (cost - from_free))

    snap["free_left"] = max(0, FREE_DAILY_LIMIT - snap["daily_used"])
    try:
        user_store.set_quota_state(
            user_id,
            snap["quota_day"],
            snap["daily_used"],
            snap["bonus_credits"],
            snap["bonus_until"],
        )
    except Exception as ex:
        logger.warning(f"set_quota_state failed: {ex!r}")
    return True, snap


def _grant_bonus_credits(user_id: int, bonus: int, days: int):
    """Add bonus credits and extend bonus validity window."""
    bonus = max(0, int(bonus or 0))
    days = max(0, int(days or 0))
    if bonus <= 0:
        return _load_quota(user_id)

    snap = _load_quota(user_id)
    if not user_store.last_read_ok:
        return snap         # unknown row: adding to it would overwrite what is there
    today = _utc_today()
    cur_until = (snap.get("bonus_until") or "").strip()
    if cur_until and cur_until >= today:
        start = cur_until
    else:
        start = today
    new_until = _add_days(start, days) if days > 0 else (cur_until or "")
    new_bonus = snap.get("bonus_credits", 0) + bonus

    try:
        user_store.set_quota_state(
            user_id,
            snap["quota_day"],
            snap["daily_used"],
            new_bonus,
            new_until,
        )
    except Exception as ex:
        logger.warning(f"set_quota_state failed: {ex!r}")
    return _load_quota(user_id)


def _estimate_request_cost(file_type: str, file_size_kb: Optional[int]) -> int:
    """Rough pre-cost estimate used for upfront confirmation on heavy files."""
    size = int(file_size_kb or 0)
    if file_type == "pdf":
        if size >= 5000:
            return 3
        if size >= 1200:
            return 2
        return 1
    if file_type == "image":
        if size >= 5000:
            return 2
    return 1


# The pack that the "ask for more" button under the limit message asks for.
LIMIT_REQUEST_PACK = "coffee1"


# A request for the smallest pack approves itself when no admin has answered in
# this many minutes (owner's decision, 2026-12-31: he is not always at hand).
# 0 switches it off, and every request waits for an admin.
AUTO_APPROVE_MINUTES = max(0, int(os.environ.get("AUTO_APPROVE_MINUTES", "10")))
AUTO_APPROVE_PACK = LIMIT_REQUEST_PACK
# Only once a person in this many days (the pack lasts 30). Without it the daily
# limit would limit nothing: ask, wait ten minutes, get 50 more, and again. The
# next request of the same person waits for an admin, who then sees a regular reader.
AUTO_APPROVE_EVERY_DAYS = max(0, int(os.environ.get("AUTO_APPROVE_EVERY_DAYS", "30")))


def _now_ts() -> int:
    return int(time.time())


def _stored_request(row: dict):
    """The request for more that waits in a person's row of the store, or None.

    {"pack", "at" (when it was asked, epoch seconds), "auto" (approves itself
    when due), "msgs" (the admins' messages that carry its buttons)}."""
    pack = str(row.get("req_pack") or "").strip()
    at = _to_int(row.get("req_at"), 0)
    if not pack or not at:
        return None
    msgs = []
    for item in str(row.get("req_msgs") or "").split(","):
        chat_id, _, message_id = item.partition(":")
        if chat_id.lstrip("-").isdigit() and message_id.isdigit():
            msgs.append((int(chat_id), int(message_id)))
    return {"pack": pack, "at": at, "auto": str(row.get("req_auto") or "") == "1", "msgs": msgs}


def _auto_approval_open(row: dict) -> bool:
    """Whether this person's next request for the smallest pack approves itself."""
    if not AUTO_APPROVE_MINUTES:
        return False
    last = _to_int(row.get("auto_at"), 0)
    return not last or _now_ts() - last >= AUTO_APPROVE_EVERY_DAYS * 86400


def _request_sent_text(ui_lang: str, auto: bool) -> str:
    if auto:
        return t_lang(ui_lang, "support_request_auto", minutes=AUTO_APPROVE_MINUTES)
    return t_lang(ui_lang, "support_payment_pending")


async def _settle_due_request(bot, user_id: int, ui_lang: str, *, stored_lang: bool = False) -> bool:
    """Approve the person's waiting request if it approves itself and its
    minutes have passed. True when the bonus was given now.

    Called by the timer started with the request and, because a container that
    restarts or goes to sleep loses that timer, also whenever the person comes
    back: a refused page, /limits, one more tap on the button. The text they got
    says "send your page again", and that is true on both paths.

    A handler passes the language of the person's update, so that the bonus line
    and the rest of the answer match. The timer has no update and sets
    stored_lang: the person's row then knows better than what it kept.

    From the first line to the end of the bookkeeping nothing is awaited, so the
    timer and a handler cannot both give the bonus."""
    if not AUTO_APPROVE_MINUTES:
        return False
    row = user_store.get_user(user_id) or {}
    if not user_store.last_read_ok:
        return False                                    # unknown is not "due"
    if stored_lang:
        ui_lang = _stored_ui_lang(row, ui_lang)
    waiting = _stored_request(row)
    if not waiting or not waiting["auto"] or _now_ts() - waiting["at"] < AUTO_APPROVE_MINUTES * 60:
        return False
    pack = SUPPORT_PACKS.get(waiting["pack"])
    if not pack:
        return False
    raw_msgs = str(row.get("req_msgs") or "")
    # _load_quota also drops an expired bonus, as the grant will.
    if _load_quota(user_id).get("unlimited"):
        user_store.set_request(user_id, "", 0, False, "")       # nothing to add to "no limit"
        return False
    if not _auto_approval_open(row):
        # This period's pack is already given or refused, or an attempt wrote
        # its mark and then failed. The request cannot approve itself any more;
        # it stays in the row for an admin, whose message still has its buttons.
        user_store.set_request(user_id, waiting["pack"], waiting["at"], False, raw_msgs)
        return False
    # The mark first, and read back: whatever fails or repeats below, a second
    # automatic pack in the same thirty days is then impossible. Every read
    # below is checked for "the store did not answer": an empty answer would
    # otherwise pass for "not saved" and the next attempt would give again.
    now, before = _now_ts(), _to_int(row.get("auto_at"), 0)
    user_store.set_auto_approved(user_id, now)
    marked = user_store.get_user(user_id) or {}
    if not user_store.last_read_ok or _to_int(marked.get("auto_at"), 0) != now:
        logger.error("An automatic approval could not be marked; nothing was given.")
        user_store.set_auto_approved(user_id, before)           # the person keeps their turn
        return False
    had = _to_int(marked.get("bonus_credits"), 0)
    snap = _grant_bonus_credits(user_id, bonus=pack["bonus"], days=pack["days"])
    given = user_store.get_user(user_id) or {}
    if not user_store.last_read_ok:
        # Unknown whether the bonus is in. The mark stays and the request goes:
        # a person who has to ask the admin is the smaller harm than a second pack.
        logger.error("An automatic approval could not be checked; its request is closed without a message.")
        user_store.set_request(user_id, "", 0, False, "")
        return False
    if _to_int(given.get("bonus_credits"), 0) < had + pack["bonus"]:
        logger.error("An automatic approval was not saved; the request stays open.")
        user_store.set_auto_approved(user_id, before)           # the person keeps their turn
        return False
    user_store.set_request(user_id, "", 0, False, "")
    log_growth_event(user_id, event_type="support_bonus_granted", source=f"auto:{waiting['pack']}")
    verdict = f"Approved automatically: user {user_id}, pack {waiting['pack']}."
    for key in waiting["msgs"]:
        _remember_closed_request(key, verdict)

    for chat_id, message_id in waiting["msgs"]:
        try:
            await bot.edit_message_text(verdict, chat_id=chat_id, message_id=message_id)
        except Exception as ex:
            logger.warning(f"automatic approval: the admin's message was not edited: {ex!r}")
    try:
        await bot.send_message(
            user_id,
            t_lang(ui_lang, "support_bonus_activated").format(
                bonus=pack["bonus"], bonus_until=(snap["bonus_until"] or "-")))
    except Exception as ex:
        logger.warning(f"automatic approval: the person could not be told: {ex!r}")
    return True


_auto_approval_tasks = set()


def _start_auto_approval(bot, user_id: int, ui_lang: str) -> None:
    """The timer of one request. Best effort: it lives only as long as this
    container does (an hour of idle on prod, five minutes on dev)."""
    async def later():
        try:
            await asyncio.sleep(AUTO_APPROVE_MINUTES * 60 + 1)
            await _settle_due_request(bot, user_id, ui_lang, stored_lang=True)
        except Exception as ex:
            logger.error(f"The automatic approval failed: {ex!r}")

    task = asyncio.get_running_loop().create_task(later())
    _auto_approval_tasks.add(task)
    task.add_done_callback(_auto_approval_tasks.discard)


def _can_ask_for_more() -> bool:
    """Whether a refused user is offered the "ask for more" button.

    The button files a request that an admin approves by hand; nothing is paid,
    because there is no payment yet. With no admin nobody would get the request,
    and in the `instant` mode the bonus would arrive with nobody asked, so in
    both cases the text must not say that the request goes to the author."""
    return SUPPORT_PAYMENT_MODE == "admin_stub" and bool(ADMIN_USER_IDS)


def _limit_reached_reply(update: Update, snap: dict, cost: int):
    """(text, keyboard) for a request that the daily limit refused.

    One message, not two: a screen reader reads every message aloud, and the
    button has to sit under the last thing the person hears.

    A large file costs 2 or 3 requests, so it can be refused while one or two
    are still left. Saying "used up" then would be false, and the person would
    stop sending photos that the bot would still read."""
    left = snap["free_left"] + snap["bonus_credits"]
    if left > 0:
        text = t(update, "limit_not_enough", cost=cost, left=left)
    else:
        text = t(update, "limit_reached", free_total=snap["free_total"])
    if not _can_ask_for_more():
        return text, None
    keyboard = InlineKeyboardMarkup([[
        InlineKeyboardButton(t(update, "limit_more_button"),
                             callback_data=f"sup:pack:{LIMIT_REQUEST_PACK}"),
    ]])
    return f"{text}\n\n{t(update, 'limit_more_hint')}", keyboard


def _build_support_admin_keyboard(user_id: int, pack_key: str, ui_lang: str,
                                  asked_at: int) -> InlineKeyboardMarkup:
    # asked_at names the request: a message of an older request must not answer
    # a newer one of the same person. (About 50 bytes of the 64 Telegram allows.)
    tail = f"{user_id}:{pack_key}:{ui_lang}:{asked_at}"
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("✅ Approve", callback_data=f"supadm:approve:{tail}"),
            InlineKeyboardButton("✖️ Reject", callback_data=f"supadm:reject:{tail}"),
        ]
    ])

async def _keep_typing(bot, chat_id: int, stop: asyncio.Event) -> None:
    while not stop.is_set():
        try:
            await bot.send_chat_action(chat_id=chat_id, action="typing")
        except Exception:
            break
        await asyncio.sleep(4)

# --- Command handlers ---
async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user_id = update.effective_user.id
    logger.info(f"User {user_id} requested help")
    # ReplyKeyboardRemove clears the legacy 1/2/3 language reply-keyboard left over
    # from an older version (current UI uses inline buttons). No-op for new users.
    # The hint about /interface is here and in /start only: "help" also follows
    # every page, and it would be read aloud each time.
    # /limits is not in the menu (MENU_COMMANDS) and the first screen is seen
    # once: without the line here nobody who came back would find the command.
    text = f"{t(update, 'help')}\n\n{t(update, 'limits_hint')}\n\n{t(update, 'interface_hint')}"
    if _is_admin(update):
        # The admin's commands are not in the menu (MENU_COMMANDS); this is
        # where an admin finds them. _is_admin is true in their own chat only.
        text = f"{text}\n\n{ADMIN_HELP}"
    await update.message.reply_text(text, reply_markup=ReplyKeyboardRemove())


async def limits_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await _settle_due_request(context.bot, update.effective_user.id, resolve_ui_lang(update))
    snap = _load_quota(update.effective_user.id)
    await update.message.reply_text(
        t(
            update,
            "limits_status",
            free_left=snap["free_left"],
            free_total=snap["free_total"],
            bonus_left=snap["bonus_credits"],
            bonus_until=(snap["bonus_until"] or "-"),
        )
    )


def build_support_keyboard(update: Update) -> InlineKeyboardMarkup:
    rows = [
        [InlineKeyboardButton(t(update, "support_pack_1"), callback_data="sup:pack:coffee1")],
        [InlineKeyboardButton(t(update, "support_pack_2"), callback_data="sup:pack:coffee2")],
        [InlineKeyboardButton(t(update, "support_pack_3"), callback_data="sup:pack:coffee3")],
        [InlineKeyboardButton(t(update, "support_custom_button"), callback_data="sup:custom")],
    ]
    return InlineKeyboardMarkup(rows)


async def support_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    log_growth_event(update.effective_user.id, event_type="support_view")
    await update.message.reply_text(t(update, "support_menu"), reply_markup=build_support_keyboard(update))

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user_id = update.effective_user.id
    lang_code = update.effective_user.language_code[:2] if update.effective_user.language_code else "Unknown"
    start_source = (context.args[0].strip() if context.args else "")[:100]
    logger.info(f"UserStartedBot: user_id={user_id}, lang={lang_code}, source={start_source or '-'}")
    log_growth_event(user_id, event_type="onboarding_start", source=start_source or None)
    await update.message.reply_text(
        f"{t(update, 'welcome')}\n\n{t(update, 'mission_intro')}\n\n"
        f"{t(update, 'start_free_quota', free_total=FREE_DAILY_LIMIT)}\n\n{t(update, 'lang_hint')}"
        f"\n\n{t(update, 'interface_hint')}",
        reply_markup=build_onboarding_keyboard(update),
    )


def build_onboarding_keyboard(update: Update) -> InlineKeyboardMarkup:
    # No "support the project" button while there is no way to pay: it led to
    # packs with no price. /donate still answers, it is only not advertised.
    return InlineKeyboardMarkup([
        [InlineKeyboardButton(t(update, "onboarding_start_button"), callback_data="onb:start")],
        [InlineKeyboardButton(t(update, "onboarding_listen_button"), callback_data="onb:listen")],
    ])

def build_language_keyboard(update: Update, detected_locale, recent=None) -> InlineKeyboardMarkup:
    """Inline keyboard: detected language pinned first (if recognized), then the
    user's recently-used languages, then the curated target-market languages,
    2 per row, de-duplicated. No typing required — built for screen-reader users
    who navigate by tapping buttons."""
    rows = []
    seen = set()
    if detected_locale in VOICE_MAP:
        info = VOICE_MAP[detected_locale]
        rows.append([InlineKeyboardButton(
            t(update, "detected_choice").format(lang=f'{info["flag"]} {info["name"]}'),
            callback_data=f"lang:{detected_locale}")])
        seen.add(detected_locale)
    ordered = []
    for code in (list(recent or []) + MENU_LANGS):
        if code in VOICE_MAP and code not in seen:
            seen.add(code)
            ordered.append(code)
    row = []
    for code in ordered:
        info = VOICE_MAP[code]
        row.append(InlineKeyboardButton(f'{info["flag"]} {info["name"]}', callback_data=f"lang:{code}"))
        if len(row) == 2:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    return InlineKeyboardMarkup(rows)


class OcrResult(NamedTuple):
    """Result of OCR + content-language detection — the bot's core extraction
    step decoupled from Telegram, so it can be reused (e.g. by the qa toolkit)."""
    text: str                   # normalized OCR text ('' when none found)
    ocr_pages: Optional[int]    # page count (None for the fallback OCR engine)
    locale2: Optional[str]      # detected content language, or None
    confidence: float           # detection confidence (text-length-weighted)
    coverage: float             # fraction of text in the dominant language
    script_lang: Optional[str]  # language inferred from a distinct script, if any
    used_fallback: bool         # True when the LLM fallback engine ran
    # Ordered (locale2, text) spans for a multilingual page, else None. When set,
    # synthesis reads each span with its own voice instead of one voice for all.
    segments: Optional[list] = None
    # Why the LLM engine was asked to re-read the page (see _rescue_reason), or
    # None. Set even when the LLM result was not used, so telemetry shows it.
    rescue_reason: Optional[str] = None


def extract_text(file_path: str, file_type: str, pinned_lang: str = None) -> OcrResult:
    """Run OCR and detect the content language for a local file.

    Mirrors what the bot does in handle_file, without Telegram coupling:
    pinned_lang in FALLBACK_LANGS routes to the fallback OCR engine (no
    detection); otherwise Azure Read extracts the text and the language is
    inferred by script first, then by Azure's per-line detection.
    """
    if pinned_lang in FALLBACK_LANGS:
        raw, raw_segments = run_fallback_ocr(file_path, file_type, pinned_lang)
        text = normalize_ocr_text(raw or "")
        if not text.strip():
            return OcrResult("", None, None, 0.0, 0.0, None, True)
        dominant, segments = _segments_from_raw(raw_segments, pinned_lang)
        return OcrResult(text, None, dominant, 1.0, 1.0, None, True, segments)

    # A pinned language on the allowlist is passed to Azure Read as a locale hint,
    # which helps recognition on hard/degraded images. Omitted in the auto-detect
    # path (pinned_lang is None), where the language isn't known yet, and for
    # languages where the hint doesn't help (see OCR_LOCALE_HINT_LANGS).
    analyze_kwargs = {"features": [DocumentAnalysisFeature.LANGUAGES]}
    if pinned_lang in OCR_LOCALE_HINT_LANGS:
        analyze_kwargs["locale"] = pinned_lang
    with open(file_path, "rb") as f:
        poller = doc_client.begin_analyze_document("prebuilt-read", f, **analyze_kwargs)
        result = poller.result()
    ocr_pages = len(result.pages)
    extracted_text = ""
    for page in result.pages:
        for line in page.lines:
            extracted_text += line.content + "\n"
    normalized_text = normalize_ocr_text(extracted_text)
    locale2, conf, coverage, script_lang, raw_segments = _read_languages(result, normalized_text)
    reason = _rescue_reason(file_path, file_type, result, normalized_text, locale2,
                            raw_segments, ocr_pages)
    segments = _tidy_segments(raw_segments, locale2) if raw_segments else None

    if reason:
        if OCR_FALLBACK == "llm" and _llm_ocr_configured():
            raw, raw_segments = run_llm_ocr(file_path, file_type, pinned_lang)
            text = normalize_ocr_text(raw or "")
            if text.strip() and _llm_text_accepted(reason, text, normalized_text):
                dominant, rescued_segments = _segments_from_raw(raw_segments, pinned_lang or "en")
                return OcrResult(text, ocr_pages, dominant, 1.0, 1.0, None, True,
                                 rescued_segments, reason)
            if text.strip():
                reason += "_rejected"
        # Nothing to read: Azure found no text, or it misread another alphabet
        # from start to end and the LLM could not help. Reading that aloud gave a
        # minute and a half of noise in a Thai voice (dev, 2026-12-28); "no text
        # found" is the honest answer.
        if not normalized_text.strip() or reason == "page_script_mismatch":
            return OcrResult("", ocr_pages, None, 0.0, 0.0, None, False, None, reason)

    return OcrResult(normalized_text, ocr_pages, locale2, conf, coverage,
                     script_lang, False, segments, reason)


def _read_languages(result, normalized_text):
    """What language an Azure Read result is in: (locale2, confidence, coverage,
    script_lang, raw_segments). raw_segments are Azure's tags as given, for
    _rescue_reason; _tidy_segments turns them into what is read aloud."""
    if not normalized_text.strip():
        return None, 0.0, 0.0, None, None
    script_lang = detect_script_language(normalized_text)
    if script_lang and script_lang in VOICE_MAP:
        # A distinct script is authoritative — Azure's per-line guess is
        # unreliable for these (e.g. Georgian was detected as Thai).
        locale2, conf, coverage = script_lang, 1.0, 1.0
    else:
        locale2, conf, coverage = detect_dominant_language(result)
        locale2, conf, coverage = _settle_cyrillic_dominant(result, locale2, conf, coverage)
    raw_segments = _raw_language_segments(result, locale2) if locale2 else None
    return locale2, conf, coverage, script_lang, raw_segments


# An LLM transcription replaces Azure's on the pixel trigger only when a script
# makes up at least this share of its letters and is (nearly) absent from Azure's.
LLM_NEW_SCRIPT_MIN_SHARE = 0.05


def _llm_text_accepted(reason, llm_text, azure_text):
    """Whether the LLM's transcription should replace Azure Read's.

    For every reason but the pixel scan Azure's text is known to be wrong, so
    yes. The pixel scan is a guess from the image, and Azure's text is a
    verbatim reading that a listener who can't see the page relies on: it gives
    way only when the model actually found what the scan suspected — text in a
    distinct script that Azure's reading lacks. Otherwise the scan misfired (a
    photo with a busy background) and the model's retelling of a page Azure
    read correctly is thrown away."""
    if reason != "unread_ink":
        return True
    llm_shares, _ = _script_shares(llm_text)
    azure_shares, _ = _script_shares(azure_text)
    return any(share >= LLM_NEW_SCRIPT_MIN_SHARE and azure_shares.get(lang, 0.0) < share / 2
               for lang, share in llm_shares.items())


# Azure's tags on a page it could not read look like confetti: a "main" language
# in a foreign alphabet plus several small unrelated ones. The Georgian test
# page came back as Thai with 4 to 6 tagged languages (Welsh, Uzbek, Javanese…)
# both as a PNG and as JPEGs of quality 70-90, a third of its letters Thai.
PAGE_MISMATCH_MIN_TAGS = 4
PAGE_SCRIPT_ABSENT_SHARE = 0.05


def _page_script_mismatch(result, locale2, text):
    """True when Azure named a distinct-alphabet language as the page language
    and the text does not bear it out: the alphabet is all but absent, or it is
    a minority of the letters and the tags are confetti. A page honestly half in
    that alphabet and half in English (two tags) is left alone — sending it to
    the LLM would trade a verbatim reading for a retelling."""
    if locale2 not in _SCRIPT_RANGE_LANGS:
        return False
    shares, _ = _script_shares(text)
    if locale2 in ("zh", "ja"):          # Han counts for either
        share = shares.get("zh", 0.0) + shares.get("ja", 0.0)
    else:
        share = shares.get(locale2, 0.0)
    if share >= 0.5:
        return False
    if share < PAGE_SCRIPT_ABSENT_SHARE:
        return True
    tags = {((getattr(lang, "locale", "") or "")[:2]).lower()
            for lang in (getattr(result, "languages", None) or [])}
    tags.discard("")
    return len(tags) >= PAGE_MISMATCH_MIN_TAGS


def _rescue_reason(file_path, file_type, result, normalized_text, locale2, segments,
                   ocr_pages, llm_available=None):
    """Why Azure Read's result can't be trusted and the LLM engine should re-read
    the page, or None when the result stands. Cheapest signals first:

    - no_text / no_voice: it found nothing, or not a language we have a voice for;
    - page_script_mismatch: it named a distinct-alphabet language as the page
      language and the text does not bear it out (see _page_script_mismatch);
    - script_mismatch: on a multilingual page it tagged a span as a
      distinct-alphabet language whose own script isn't actually there (a
      Georgian page tagged Thai+English+Indonesian);
    - hidden_script: a chunk of the text is in a distinct script it never tagged;
    - unread_ink: the worst case, visible only in the pixels. Azure can silently
      DROP text in a script it can't read when the page also has a readable
      language, leaving NO trace in the result (a Georgian+English contract comes
      back as clean, confident English with the Georgian column simply gone).

    Real multilingual Latin/Cyrillic pairs (kk+ru+en etc.) have no script to
    mismatch and are left alone. `segments` are Azure's tags as given
    (_raw_language_segments), before any are folded into another voice.
    llm_available lets the qa bench ask "would this page be rescued in prod" on a
    machine without the Claude key."""
    if not normalized_text.strip():
        return "no_text"
    if locale2 not in VOICE_MAP:
        return "no_voice"
    # The page language itself first: Azure can call a whole Georgian page Thai
    # (seen on dev, 2026-12-28: the same page that came back split into several
    # languages as a PNG got one tag after Telegram's JPEG compression).
    if _page_script_mismatch(result, locale2, normalized_text):
        return "page_script_mismatch"
    if segments and any(not _segment_script_matches(loc, text) for loc, text in segments):
        return "script_mismatch"
    if _has_hidden_distinct_script(normalized_text, locale2):
        return "hidden_script"
    if llm_available is None:
        llm_available = OCR_FALLBACK == "llm" and _llm_ocr_configured()
    # The pixel scan is only worth running when the LLM can act on it.
    if (llm_available and _ink_scan_eligible(file_type, ocr_pages)
            and _unread_ink_fraction(file_path, file_type, result) >= UNREAD_INK_MIN_FRACTION):
        return "unread_ink"
    return None


async def _safe_edit_text(message, text, **kwargs):
    """Edit a status message without letting a Telegram edit failure abort the
    flow. A cold-start update redelivery can leave a just-sent status message
    momentarily non-editable ("Message can't be edited") — but a failed cosmetic
    status update must never stop us from delivering the OCR audio. Falls back to
    a fresh message so any attached keyboard/menu still reaches the user."""
    try:
        await message.edit_text(text, **kwargs)
    except Exception as ex:
        logger.warning(f"status edit_text failed, sending fresh message: {ex!r}")
        try:
            await message.chat.send_message(text, **kwargs)
        except Exception as ex2:
            logger.warning(f"status fallback send_message failed: {ex2!r}")


async def _process_file_payload(
        update: Update,
        context: ContextTypes.DEFAULT_TYPE,
        file_id: str,
        file_type: str,
        file_size_kb: Optional[int],
        cost_credits: int,
        queue_ms: Optional[int] = None,
        media_group: Optional[bool] = None,
) -> None:
    """Download → OCR/detect → synthesize flow for an accepted file payload."""
    user_id = update.effective_user.id
    chat_id = update.effective_chat.id
    # No reply_markup here: Telegram refuses to edit a message that was sent with
    # a reply keyboard (ReplyKeyboardRemove included), so every later status edit
    # failed and went out as one more message — noise for a screen reader. The
    # legacy 1/2/3 keyboard is still cleared in on_text_message.
    status_message = await context.bot.send_message(chat_id, t(update, "analyzing"))
    telemetry = {"queue_ms": queue_ms, "media_group": media_group}
    stop_typing = asyncio.Event()
    typing_task = asyncio.create_task(_keep_typing(context.bot, chat_id, stop_typing))
    file_path = None
    t0 = time.monotonic()
    try:
        tg_file = await context.bot.get_file(file_id)
        file_path = tempfile.mktemp()
        await tg_file.download_to_drive(file_path)

        prefs = user_store.get_user(user_id)
        default_lang = (prefs.get("default_lang") or "").strip()

        if default_lang in FALLBACK_LANGS:
            ocr = await asyncio.to_thread(extract_text, file_path, file_type, default_lang)
            normalized_text = ocr.text
            ocr_ms = round((time.monotonic() - t0) * 1000)
            if not normalized_text.strip():
                await _safe_edit_text(status_message,t(update, "no_text"))
                await context.bot.send_message(chat_id, t(update, "help"))
                log_usage(user_id, status="failure", reason="no_text_fallback",
                          file_type=file_type, file_size_kb=file_size_kb, duration_ms=ocr_ms,
                          cost_credits=cost_credits, ocr_engine="llm", **telemetry)
                return
            telemetry["ocr_engine"] = "llm"
            context.user_data["ocr_job"] = {
                "text": normalized_text, "ocr_pages": ocr.ocr_pages, "ocr_ms": ocr_ms,
                "file_type": file_type, "file_size_kb": file_size_kb, "cost_credits": cost_credits,
                "telemetry": telemetry,
            }
            info = VOICE_MAP[default_lang]
            await _safe_edit_text(status_message,
                t(update, "using_default").format(lang=f'{info["flag"]} {info["name"]}')
            )
            stop_typing.set()
            await synthesize_and_send(update, context, default_lang, status_message=None)
            return

        hint_lang = default_lang if default_lang in OCR_LOCALE_HINT_LANGS else None
        # In a thread: OCR takes seconds, and blocking the event loop kept the
        # webhook from answering Telegram, which then re-sent the same update.
        ocr = await asyncio.to_thread(extract_text, file_path, file_type, hint_lang)
        normalized_text = ocr.text
        ocr_pages = ocr.ocr_pages
        ocr_ms = round((time.monotonic() - t0) * 1000)
        telemetry["ocr_engine"] = "llm" if ocr.used_fallback else "read"
        telemetry["rescue_reason"] = ocr.rescue_reason

        if not normalized_text.strip():
            logger.info(f"User {user_id} uploaded a file with no detectable text")
            await _safe_edit_text(status_message,t(update, "no_text"))
            await context.bot.send_message(chat_id, t(update, "help"))
            log_usage(user_id, status="failure", reason="no_text", ocr_pages=ocr_pages,
                      file_type=file_type, file_size_kb=file_size_kb, duration_ms=ocr_ms,
                      cost_credits=cost_credits, **telemetry)
            return

        locale2, conf, coverage = ocr.locale2, ocr.confidence, ocr.coverage
        logger.info(f"User {user_id}: script={ocr.script_lang} lang={locale2} conf={conf:.2f} "
                    f"coverage={coverage:.2f} engine={telemetry['ocr_engine']} "
                    f"rescue={ocr.rescue_reason}")
        context.user_data["ocr_job"] = {
            "text": normalized_text, "ocr_pages": ocr_pages, "ocr_ms": ocr_ms,
            "file_type": file_type, "file_size_kb": file_size_kb, "cost_credits": cost_credits,
            "segments": ocr.segments, "telemetry": telemetry,
        }

        if default_lang in VOICE_MAP:
            info = VOICE_MAP[default_lang]
            await _safe_edit_text(status_message,
                t(update, "using_default").format(lang=f'{info["flag"]} {info["name"]}')
            )
            stop_typing.set()
            await synthesize_and_send(update, context, default_lang, status_message=None)
        elif ocr.segments:
            # Genuinely multilingual page: read every part with its own voice
            # instead of forcing one language (or sending the user to the menu).
            seg_locs = []
            for loc, _ in ocr.segments:
                if loc not in seg_locs:
                    seg_locs.append(loc)
            label = " + ".join(f'{VOICE_MAP[l]["flag"]} {VOICE_MAP[l]["name"]}'
                               for l in seg_locs if l in VOICE_MAP)
            await _safe_edit_text(status_message,t(update, "detected_lang").format(lang=label))
            stop_typing.set()
            await synthesize_and_send(update, context, locale2, status_message=None,
                                      use_segments=True)
        elif (locale2 in VOICE_MAP and conf >= AUTO_DETECT_MIN_CONFIDENCE
                and coverage >= AUTO_DETECT_MIN_COVERAGE):
            info = VOICE_MAP[locale2]
            await _safe_edit_text(status_message,
                t(update, "detected_lang").format(lang=f'{info["flag"]} {info["name"]}')
            )
            stop_typing.set()
            await synthesize_and_send(update, context, locale2, status_message=None)
        else:
            recent = [c for c in prefs.get("recent", "").split(",") if c]
            await _safe_edit_text(status_message,
                t(update, "choose_language"),
                reply_markup=build_language_keyboard(update, locale2, recent)
            )
    except Exception as e:
        logger.error(f"OCR/handle exception for user {user_id}: {e!r}")
        logger.error(traceback.format_exc())
        try:
            await _safe_edit_text(status_message,t(update, "generic_error"))
        except Exception:
            await context.bot.send_message(chat_id, t(update, "generic_error"))
        await context.bot.send_message(chat_id, t(update, "help"))
        log_usage(user_id, status="failure", reason="ocr_exception",
                  file_type=file_type, file_size_kb=file_size_kb,
                  duration_ms=round((time.monotonic() - t0) * 1000),
                  cost_credits=cost_credits, **telemetry)
    finally:
        stop_typing.set()
        typing_task.cancel()
        try:
            await typing_task
        except asyncio.CancelledError:
            pass
        remove_temp_file(file_path)


async def handle_file(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Entry point for document/photo uploads with pre-cost guard for heavy files."""
    user_id = update.effective_user.id
    chat_id = update.effective_chat.id
    logger.info(f"User {user_id} sent a file or photo")
    file = update.message.document or update.message.photo[-1]
    mime_type = getattr(file, "mime_type", None)
    file_size = getattr(file, "file_size", None)
    file_type = classify_file_type(mime_type if mime_type else "image/jpeg")
    file_size_kb = round(file_size / 1024) if file_size else None
    file_id = getattr(file, "file_id", "")
    logger.info(
        f"File attributes for user {user_id}: "
        f"type={type(file)}, "
        f"file_name={getattr(file,'file_name',None)}, "
        f"mime_type={mime_type}, "
        f"file_size={file_size}"
    )
    if not is_supported_file(file):
        await update.message.reply_text(t(update, "unsupported_file"))
        log_usage(user_id, status="failure", reason="unsupported_file",
                  file_type=file_type, file_size_kb=file_size_kb)
        return

    cost = _estimate_request_cost(file_type, file_size_kb)
    if cost >= PRECOST_CONFIRM_MIN_COST:
        context.user_data["pending_precost"] = {
            "file_id": file_id,
            "file_type": file_type,
            "file_size_kb": file_size_kb,
            "cost": cost,
            "media_group": bool(update.message.media_group_id),
        }
        log_growth_event(user_id, event_type="precost_prompt_shown", source=str(cost))
        await update.message.reply_text(
            t(update, "precost_prompt").format(cost=cost),
            reply_markup=InlineKeyboardMarkup([[
                InlineKeyboardButton(t(update, "precost_continue_button"), callback_data="pre:ok"),
                InlineKeyboardButton(t(update, "precost_cancel_button"), callback_data="pre:cancel"),
            ]])
        )
        return

    ok, snap = _consume_quota(user_id, cost=cost)
    if not ok and await _settle_due_request(context.bot, user_id, resolve_ui_lang(update)):
        # The person's request for more had waited its minutes: the bonus is in.
        ok, snap = _consume_quota(user_id, cost=cost)
    if not ok:
        text, keyboard = _limit_reached_reply(update, snap, cost)
        await update.message.reply_text(text, reply_markup=keyboard)
        log_usage(user_id, status="failure", reason="quota_exceeded",
                  file_type=file_type, file_size_kb=file_size_kb, cost_credits=cost)
        return

    # How long the message waited for us: the container waking up, plus any
    # earlier update still being processed (updates are handled one at a time,
    # so photo N of an album also waits for photos 1..N-1).
    queue_ms = None
    if update.message.date:
        queue_ms = max(0, round((datetime.now(timezone.utc) - update.message.date).total_seconds() * 1000))
    await _process_file_payload(update, context, file_id=file_id, file_type=file_type,
                                file_size_kb=file_size_kb, cost_credits=cost,
                                queue_ms=queue_ms,
                                media_group=bool(update.message.media_group_id))


async def on_precost_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await _answer_callback(query)
    action = (query.data or "").split(":", 1)[-1]
    pending = context.user_data.get("pending_precost")
    if not pending:
        await context.bot.send_message(update.effective_chat.id, t(update, "help"))
        return

    user_id = update.effective_user.id
    if action != "ok":
        log_growth_event(user_id, event_type="precost_cancel")
        context.user_data.pop("pending_precost", None)
        await context.bot.send_message(update.effective_chat.id, t(update, "precost_cancelled"))
        return

    cost = int(pending.get("cost") or 1)
    ok, snap = _consume_quota(user_id, cost=cost)
    if not ok and await _settle_due_request(context.bot, user_id, resolve_ui_lang(update)):
        ok, snap = _consume_quota(user_id, cost=cost)
    if not ok:
        context.user_data.pop("pending_precost", None)
        text, keyboard = _limit_reached_reply(update, snap, cost)
        await context.bot.send_message(update.effective_chat.id, text, reply_markup=keyboard)
        log_usage(user_id, status="failure", reason="quota_exceeded",
                  file_type=pending.get("file_type"), file_size_kb=pending.get("file_size_kb"),
                  cost_credits=cost)
        return

    log_growth_event(user_id, event_type="precost_confirm", source=str(cost))
    context.user_data.pop("pending_precost", None)
    await _process_file_payload(
        update,
        context,
        file_id=pending.get("file_id") or "",
        file_type=pending.get("file_type") or "other",
        file_size_kb=pending.get("file_size_kb"),
        cost_credits=cost,
        # No queue_ms here: the wait was the user reading the prompt, not us.
        media_group=pending.get("media_group"),
    )

def prepare_tts_text(text: str, locale2: str) -> str:
    """Light, language-specific text cleanup before synthesis.

    Ukrainian only (ru/en already sound fine, so we don't touch them):
    - The OCR flattens м²→м2 / м³→м3, which the uk voice reads as "ем два"; we
      expand those to words.
    - The uk voice reads large numbers digit by digit ("один два п'ять нуль…")
      and ignores <say-as>, so we spell them out as words ("один мільйон двісті
      п'ятдесят тисяч") via num2words. Times/dates/codes/phones/years are left
      alone (only standalone integers of 5+ digits, or space-grouped millions).
    """
    if locale2 == "uk":
        text = re.sub(r'(?<=\d)\s*м\s*[²2](?![\d²³])', ' квадратних метрів', text)
        text = re.sub(r'(?<=\d)\s*м\s*[³3](?![\d²³])', ' кубічних метрів', text)
        text = _spell_large_numbers(text, "uk")
    return text


def _spell_large_numbers(text: str, lang: str) -> str:
    """Replace large integers (grouped "1 250 000" or plain "1250000") with their
    word form so a voice can't read them digit by digit. num2words is imported
    lazily and missing it degrades gracefully (number left as-is)."""
    try:
        from num2words import num2words
    except ImportError:
        return text

    def repl(m):
        try:
            return num2words(int(m.group(0).replace(' ', '')), lang=lang)
        except Exception:
            return m.group(0)

    text = re.sub(r'(?<!\d)\d{1,3}(?: \d{3}){2,}(?!\d)', repl, text)  # grouped millions
    text = re.sub(r'(?<![\d.:+\-])\d{5,}(?![\d.:\-])', repl, text)     # plain 5+ digits
    return text


def _voice_ssml_block(seg_text: str, seg_locale: str) -> str:
    """One <voice> element for a span, with language-specific text cleanup."""
    info = VOICE_MAP.get(seg_locale) or VOICE_MAP["en"]
    body = escape_ssml(prepare_tts_text(seg_text, seg_locale))
    return f'  <voice name="{info["voice"]}">\n    {body}\n  </voice>'


def _speak(config, ssml: str, out_path: str):
    """One request to one Speech resource; the audio goes to out_path."""
    synthesizer = SpeechSynthesizer(
        speech_config=config, audio_config=AudioConfig(filename=out_path)
    )
    result = synthesizer.speak_ssml_async(ssml).get()
    del synthesizer
    return result


def _synthesis_failure_text(result) -> str:
    """Why a synthesis did not complete, for the log."""
    text = f"reason={result.reason}"
    try:
        if result.reason == ResultReason.Canceled:
            details = result.cancellation_details
            text += f" cancellation={details.reason}"
            if details.reason == CancellationReason.Error:
                text += f" details={details.error_details}"
    except Exception:
        pass
    return text


def synthesize_with_tier(text: str, locale2: str, out_path: str, segments=None):
    """Synthesize `text` to an Ogg/Opus file at out_path (the format Telegram
    voice messages use, see _make_speech_config) with the voice for locale2
    (English fallback). Returns (result, tier): the Azure SpeechSynthesisResult,
    so callers can inspect result.reason / cancellation_details, and the Speech
    resource that answered:
      "free"      the free resource read the text;
      "paid"      the paid resource read it (there is no free one, or it rests);
      "fallback"  the free resource was asked for this text and failed, then
                  the paid one was asked.

    `segments` (list of (locale2, text)) renders a multilingual page with one
    voice per span; when None, the whole text is read with the locale2 voice.

    The free resource is asked first when there is one. Whatever goes wrong
    there (the month's allowance is used up, more than 20 requests in a minute,
    a bad key, the network), the paid resource reads the same text, so the
    listener gets the audio either way.

    Nothing here limits how long the free attempt may take. The Speech SDK ends
    a synthesis that stops sending audio (PropertyId.SpeechSynthesis_
    FrameTimeoutInterval: at least 10 seconds without a frame), and the log line
    below says how long the failed attempt took."""
    global _free_speech_paused_until
    dom = VOICE_MAP.get(locale2) or VOICE_MAP["en"]
    if segments and len(segments) > 1:
        voices = "\n".join(_voice_ssml_block(seg_text, seg_loc)
                           for seg_loc, seg_text in segments)
    else:
        voices = _voice_ssml_block(text, locale2)
    ssml = f"""
<speak version="1.0" xmlns="http://www.w3.org/2001/10/synthesis" xml:lang="{dom['lang_code']}">
{voices}
</speak>
"""
    free_failure = None
    if free_speech_config is not None and time.monotonic() >= _free_speech_paused_until:
        started = time.monotonic()
        try:
            result = _speak(free_speech_config, ssml, out_path)
            if result.reason == ResultReason.SynthesizingAudioCompleted:
                return result, "free"
            free_failure = _synthesis_failure_text(result)
        except Exception as ex:
            free_failure = repr(ex)
        free_failure += f", after {time.monotonic() - started:.1f} s"
        remove_temp_file(out_path)      # half an audio file must not survive

    if free_failure is None:
        return _speak(speech_config, ssml, out_path), "paid"

    try:
        result = _speak(speech_config, ssml, out_path)
    except Exception:
        logger.warning("The free Speech resource failed (%s), and the paid one raised an error.",
                       free_failure)
        raise
    if result.reason == ResultReason.SynthesizingAudioCompleted:
        # The paid resource read the same text, so the fault was the free one's.
        # When both fail it is the text or the service, and a pause would only
        # move pages to the paid resource for nothing.
        _free_speech_paused_until = time.monotonic() + FREE_SPEECH_PAUSE_S
        logger.warning("The free Speech resource failed (%s); the paid one read the text "
                       "and takes the requests of the next %d s.",
                       free_failure, FREE_SPEECH_PAUSE_S)
    else:
        logger.warning("The free Speech resource failed (%s), and the paid one failed too.",
                       free_failure)
    return result, "fallback"


def synthesize_to_file(text: str, locale2: str, out_path: str, segments=None):
    """synthesize_with_tier without the tier: only the Azure result. No Telegram
    coupling, so it's reusable by the qa toolkit."""
    return synthesize_with_tier(text, locale2, out_path, segments)[0]


def _audio_seconds(result):
    """Length of the synthesized audio in whole seconds, for sendVoice, or None.

    Telegram works out the duration of an uploaded voice file by itself only
    while the file is small (up to about 1 MB). Past that the voice message
    arrived showing 0:00 — seen on dev on 2026-12-28 with a 2-minute page — so
    we always say how long the audio is; the Speech SDK knows."""
    try:
        return max(1, round(result.audio_duration.total_seconds()))
    except Exception:
        return None


async def synthesize_and_send(update: Update, context: ContextTypes.DEFAULT_TYPE,
                              locale2: str, status_message=None,
                              use_segments: bool = False) -> None:
    """Synthesize the stored OCR text into a voice message in the chosen language.
    Shared by the auto-detect path and the manual inline-picker callback.

    use_segments reads a multilingual page with one voice per language span (auto
    path only); a manually-picked or pinned language always reads in one voice."""
    user_id = update.effective_user.id
    chat_id = update.effective_chat.id
    job = context.user_data.get("ocr_job")
    if not job:
        # Stale callback (e.g. after a scale-to-zero restart) — nothing to synthesize.
        await context.bot.send_message(chat_id, t(update, "help"))
        return

    info = VOICE_MAP.get(locale2) or VOICE_MAP["en"]
    lang_label = f'{info["flag"]} {info["name"]}'
    normalized_text = job["text"]
    ocr_pages = job.get("ocr_pages")
    ocr_ms = job.get("ocr_ms", 0)
    file_type = job.get("file_type")
    file_size_kb = job.get("file_size_kb")
    cost_credits = job.get("cost_credits")
    telemetry = dict(job.get("telemetry") or {})

    ogg_path = None
    t0 = time.monotonic()
    stop_typing = asyncio.Event()
    typing_task = asyncio.create_task(_keep_typing(context.bot, chat_id, stop_typing))

    def elapsed_ms():
        return ocr_ms + round((time.monotonic() - t0) * 1000)

    try:
        if status_message is not None:
            try:
                await _safe_edit_text(status_message,t(update, "generating_audio").format(lang=lang_label))
            except Exception:
                status_message = None
        if status_message is None:
            status_message = await context.bot.send_message(
                chat_id, t(update, "generating_audio").format(lang=lang_label)
            )

        ogg_path = f"{tempfile.mktemp()}.ogg"
        segments = job.get("segments") if use_segments else None
        telemetry["voices"] = len({loc for loc, _ in segments}) if segments else 1
        result, telemetry["speech_tier"] = await asyncio.to_thread(
            synthesize_with_tier, normalized_text, locale2, ogg_path, segments)

        if result.reason != ResultReason.SynthesizingAudioCompleted:
            error_message = "Speech synthesis failed."
            if result.reason == ResultReason.Canceled:
                cancellation_details = result.cancellation_details
                error_message += f" Reason: {cancellation_details.reason}."
                if cancellation_details.reason == CancellationReason.Error:
                    error_message += f" Error details: {cancellation_details.error_details}"
            logger.error(f"Speech synthesis error for user {user_id}: {error_message}")
            await context.bot.send_message(chat_id, t(update, "synthesis_error"))
            await context.bot.send_message(chat_id, t(update, "help"))
            log_usage(user_id, status="failure", reason="synthesis_error", language=info["name"],
                      ocr_pages=ocr_pages, file_type=file_type, file_size_kb=file_size_kb,
                      duration_ms=elapsed_ms(), cost_credits=cost_credits, **telemetry)
            return

        with open(ogg_path, "rb") as voice_file:
            await context.bot.send_voice(chat_id=chat_id, voice=voice_file,
                                         duration=_audio_seconds(result))
        await context.bot.send_message(chat_id, t(update, "playback_tip"))
        await context.bot.send_message(chat_id, t(update, "help"))
        logger.info(f"User {user_id} processed a file in language {locale2}")
        log_usage(user_id, status="success", language=info["name"], ocr_pages=ocr_pages,
                  tts_chars=len(normalized_text), file_type=file_type, file_size_kb=file_size_kb,
                  duration_ms=elapsed_ms(), cost_credits=cost_credits, **telemetry)

    except Exception as e:
        logger.error(f"Exception for user {user_id}: {e!r}")
        logger.error(traceback.format_exc())
        await context.bot.send_message(chat_id, t(update, "generic_error"))
        await context.bot.send_message(chat_id, t(update, "help"))
        log_usage(user_id, status="failure", reason="exception", language=info["name"],
                  ocr_pages=ocr_pages, file_type=file_type, file_size_kb=file_size_kb,
                  duration_ms=elapsed_ms(), cost_credits=cost_credits, **telemetry)
    finally:
        stop_typing.set()
        typing_task.cancel()
        try:
            await typing_task
        except asyncio.CancelledError:
            pass
        try:
            if status_message is not None:
                await status_message.delete()
        except Exception:
            pass
        remove_temp_file(ogg_path)
        context.user_data.pop("ocr_job", None)


async def on_language_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await _answer_callback(query)
    data = query.data or ""
    if not data.startswith("lang:"):
        return
    locale2 = data.split(":", 1)[1]
    if locale2 in VOICE_MAP:
        try:
            user_store.add_recent_lang(update.effective_user.id, locale2)
        except Exception as ex:
            logger.warning(f"add_recent_lang failed: {ex!r}")
    await synthesize_and_send(update, context, locale2, status_message=query.message)


def build_default_lang_keyboard(update: Update) -> InlineKeyboardMarkup:
    """Picker for the /language command: 'Auto-detect' plus the curated languages."""
    rows = [[InlineKeyboardButton(t(update, "auto_button"), callback_data="setlang:auto")]]
    row = []
    for code in MENU_LANGS:
        info = VOICE_MAP[code]
        row.append(InlineKeyboardButton(f'{info["flag"]} {info["name"]}', callback_data=f"setlang:{code}"))
        if len(row) == 2:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    return InlineKeyboardMarkup(rows)


async def language_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.message.reply_text(
        t(update, "language_menu"), reply_markup=build_default_lang_keyboard(update)
    )


async def on_setlang_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await _answer_callback(query)
    data = query.data or ""
    if not data.startswith("setlang:"):
        return
    choice = data.split(":", 1)[1]
    user_id = update.effective_user.id
    if choice == "auto":
        try:
            user_store.set_default_lang(user_id, "")
        except Exception as ex:
            logger.warning(f"set_default_lang failed: {ex!r}")
        await query.edit_message_text(t(update, "default_auto"))
    elif choice in VOICE_MAP:
        try:
            user_store.set_default_lang(user_id, choice)
        except Exception as ex:
            logger.warning(f"set_default_lang failed: {ex!r}")
        info = VOICE_MAP[choice]
        await query.edit_message_text(
            t(update, "default_set").format(lang=f'{info["flag"]} {info["name"]}')
        )


# --- The interface language: /interface and the command menus ------------------

def build_interface_keyboard(update: Update) -> InlineKeyboardMarkup:
    """One language a row, each under its own name. No flags or other emoji: a
    screen reader says "flag of Ukraine" before it says the name."""
    user = update.effective_user
    chosen, _ = _ui_langs.get(user.id, ("", ""))

    def button(label, code, current):
        if current:
            label = t(update, "interface_current", lang=label)
        return [InlineKeyboardButton(label, callback_data=f"uilang:{code}")]

    rows = [button(t(update, "interface_auto_button"), "auto", not chosen)]
    rows += [button(MESSAGES[code]["lang_name"], code, code == chosen) for code in MESSAGES]
    return InlineKeyboardMarkup(rows)


async def interface_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.effective_message.reply_text(
        t(update, "interface_menu"), reply_markup=build_interface_keyboard(update)
    )


async def on_interface_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await _answer_callback(query)
    prefix, _, choice = (query.data or "").partition(":")
    if prefix != "uilang" or (choice != "auto" and choice not in MESSAGES):
        return
    user = update.effective_user
    chat = update.effective_chat
    had = resolve_ui_lang(update)
    wanted = "" if choice == "auto" else choice

    async def say(text: str) -> None:
        try:
            # A button of a message too old to be sent along has no chat.
            await context.bot.send_message(chat.id if chat else user.id, text)
        except Exception as ex:
            logger.warning(f"interface language: the person could not be told: {ex!r}")

    # The store logs a failed write and goes on: confirm only what reads back.
    user_store.set_ui_lang(user.id, wanted)
    row = user_store.get_user_quick(user.id) or {}
    if not user_store.last_read_ok or str(row.get("ui_lang") or "") != wanted:
        logger.warning("The choice of the interface language was not saved.")
        await say(t_lang(had, "generic_error"))
        return

    _remember_ui_lang(user.id, wanted, _tg_code(user.language_code) or str(row.get("tg_lang") or ""))
    lang = resolve_ui_lang(update)
    # .format and not a keyword of t_lang: its first argument is called `lang` too.
    text = t_lang(lang, "interface_set" if wanted else "interface_auto_set").format(
        lang=MESSAGES[lang]["lang_name"])
    try:
        await query.edit_message_text(text)
    except Exception as ex:
        # A repeated tap: the message says this already, and a second one
        # would be read aloud to the person once more.
        if not (isinstance(ex, BadRequest) and "not modified" in str(ex).lower()):
            logger.warning(f"interface language: the menu was not edited: {ex!r}")
            await say(text)

    if chat is not None and chat.type == "private":
        # A menu still being healed would otherwise land on top of the new one.
        running = _menu_tasks.get(user.id)
        if running and not running.done():
            await asyncio.wait({running})
        commands, sig = _chat_menu(lang, wanted)
        await _set_chat_menu(context.bot, chat.id, user.id, commands, sig)
    log_growth_event(user.id, event_type="ui_lang_set", source=choice)


# The menu is four commands, each named in a few words, and it is the same for
# everybody. Telegram on Android opens it about four rows high: what is below
# hides until the sheet is dragged up, and a name that does not fit its row
# takes a second one. With six commands, four more for an admin and names such
# as "Audio language (or auto-detect)" the owner's phone showed ten rows on
# 2026-12-31. A screen reader also reads every row on the way to the one wanted.
# What is not in the menu still answers when typed: /start; /limits, which the
# first screen names; /donate, not advertised while there is no way to pay (a
# person at the daily limit gets a button instead); and the admin's commands,
# which /help lists for an admin (ADMIN_HELP). qa/test_ui_lang.py holds the
# menu to four rows and each name to one row.
MENU_COMMANDS = ("help", "language", "interface", "feedback")

ADMIN_HELP = (
    "Admin commands (only an admin gets this part):\n"
    "/unlimited: who has unlimited access, with a button to revoke it; "
    "/unlimited <id> grants it\n"
    "/feedback_recent: the last 10 feedback messages\n"
    "/feedback_stats: feedback in numbers\n"
    "/feedback_digest: what to improve, by Claude"
)


def _public_commands(lang: str) -> list:
    return [BotCommand(name, t_lang(lang, f"cmd_{name}")) for name in MENU_COMMANDS]


def _menu_signature(commands: list) -> str:
    listed = "\n".join(f"{c.command}\t{c.description}" for c in commands)
    return hashlib.sha1(listed.encode("utf-8")).hexdigest()[:12]


def _chat_menu(lang: str, chosen: str):
    """(commands, signature) of the menu that belongs to this private chat
    alone, or (None, "") when the default menu of their language is the one."""
    if not chosen:
        return None, ""
    commands = _public_commands(lang)
    return commands, _menu_signature(commands)


async def _set_chat_menu(bot, chat_id: int, user_id, commands, sig: str) -> None:
    """Never raises. The signature is stored only after Telegram took the menu,
    so that a refused one is tried again with the person's next update."""
    try:
        scope = BotCommandScopeChat(chat_id=chat_id)
        if commands is None:
            await bot.delete_my_commands(scope=scope)
        else:
            await bot.set_my_commands(commands, scope=scope)
        user_store.set_menu_sig(user_id, sig)
    except Exception as ex:
        logger.warning(f"The command menu of a chat was not set: {ex!r}")


_menu_tasks = {}        # user id -> the task that is setting their chat menu


def _heal_chat_menu(update: Update, context: ContextTypes.DEFAULT_TYPE,
                    lang: str, chosen: str, stored_sig: str) -> None:
    """Set the chat's menu again when it is not the one this code would set. A
    release that changes the command list must not leave everyone who chose a
    language with last release's menu; a menu that Telegram refused, or did not
    delete on "automatic", is retried the same way. In the background: the
    person's page does not wait for a menu."""
    chat = update.effective_chat
    user_id = update.effective_user.id
    if chat is None or chat.type != "private" or not (chosen or stored_sig):
        return
    # A menu can be set again on every update when the menu_sig write keeps
    # failing (the store cannot write at all then). Accepted: the call is in
    # the background.
    commands, sig = _chat_menu(lang, chosen)
    running = _menu_tasks.get(user_id)
    if sig == stored_sig or (running and not running.done()):
        return
    task = asyncio.get_running_loop().create_task(
        _set_chat_menu(context.bot, chat.id, user_id, commands, sig))
    _menu_tasks[user_id] = task

    def forget(done):
        if _menu_tasks.get(user_id) is done:
            del _menu_tasks[user_id]

    task.add_done_callback(forget)


async def on_onboarding_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await _answer_callback(query)
    action = (query.data or "").split(":", 1)[-1]

    if action == "start":
        await context.bot.send_message(update.effective_chat.id, t(update, "onboarding_started"))
        await context.bot.send_message(update.effective_chat.id, t(update, "help"))
        return

    if action == "support":
        # /start no longer shows this button; a /start message sent before that still has it.
        log_growth_event(update.effective_user.id, event_type="support_view", source="onboarding")
        await context.bot.send_message(
            update.effective_chat.id,
            t(update, "support_menu"),
            reply_markup=build_support_keyboard(update),
        )
        return

    if action == "listen":
        # The voice is the language of the text that is read: English words in
        # a Polish voice are noise to the person who asked to hear them.
        locale2 = resolve_ui_lang(update)
        mission = MESSAGES[locale2].get("mission_short_audio")
        if not mission or locale2 not in VOICE_MAP:
            locale2, mission = "en", MESSAGES["en"]["mission_short_audio"]
        ogg_path = f"{tempfile.mktemp()}.ogg"
        try:
            result = await asyncio.to_thread(
                synthesize_to_file, mission, locale2, ogg_path)
            with open(ogg_path, "rb") as voice_file:
                await context.bot.send_voice(chat_id=update.effective_chat.id, voice=voice_file,
                                             duration=_audio_seconds(result))
        except Exception as ex:
            logger.warning(f"mission audio failed: {ex!r}")
            await context.bot.send_message(update.effective_chat.id, t(update, "mission_audio_error"))
        finally:
            remove_temp_file(ogg_path)


async def on_support_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await _answer_callback(query)
    data = query.data or ""
    parts = data.split(":")
    if len(parts) < 2 or parts[0] != "sup":
        return

    user_id = update.effective_user.id
    if parts[1] == "custom":
        log_growth_event(user_id, event_type="support_custom_click")
        await context.bot.send_message(update.effective_chat.id, t(update, "support_custom"))
        return

    if len(parts) == 3 and parts[1] == "pack":
        pack_key = parts[2]
        pack = SUPPORT_PACKS.get(pack_key)
        if not pack:
            return
        ui_lang = resolve_ui_lang(update)
        log_growth_event(user_id, event_type="support_pack_click", source=pack_key)
        if SUPPORT_PAYMENT_MODE == "admin_stub":
            chat_id = update.effective_chat.id
            snap = _load_quota(user_id)
            if snap.get("unlimited"):
                # Nothing to ask for, and a bonus cannot be added to "no limit".
                await context.bot.send_message(chat_id, t(
                    update, "limits_status", free_left=snap["free_left"], free_total=snap["free_total"],
                    bonus_left=snap["bonus_credits"], bonus_until=(snap["bonus_until"] or "-")))
                return
            # The minutes of an earlier request may have passed: then this tap is its answer.
            if await _settle_due_request(context.bot, user_id, ui_lang):
                return
            row = user_store.get_user(user_id) or {}
            if not user_store.last_read_ok:
                await context.bot.send_message(chat_id, t(update, "generic_error"))
                return
            waiting = _stored_request(row)
            # With the automatic approval switched off, a request saved as
            # automatic waits for an admin like any other.
            waits_auto = bool(waiting and waiting["auto"] and AUTO_APPROVE_MINUTES)
            if waiting and (waits_auto or _now_ts() - waiting["at"] < 86400):
                # The request is already in the admin's chat: say so again and
                # do not send a second one. One that waits for an admin can be
                # asked again after a day.
                await context.bot.send_message(chat_id, _request_sent_text(ui_lang, waits_auto))
                return
            auto = pack_key == AUTO_APPROVE_PACK and _auto_approval_open(row)
            asked_at = _now_ts()
            # Saved before anybody is told: what waits in the store is what can
            # be approved later, by an admin or by itself. Read back as this very
            # request: an older one in the row must not pass for it.
            user_store.set_request(user_id, pack_key, asked_at, auto, "")
            def undo_request():
                # A request that no admin has received must not wait in the row
                # and approve itself: put back what was there before.
                if waiting:
                    user_store.set_request(user_id, waiting["pack"], waiting["at"], waiting["auto"],
                                           str(row.get("req_msgs") or ""))
                else:
                    user_store.set_request(user_id, "", 0, False, "")

            saved_row = user_store.get_user(user_id) or {}
            saved = _stored_request(saved_row) if user_store.last_read_ok else None
            if not saved or (saved["pack"], saved["at"], saved["auto"]) != (pack_key, asked_at, auto):
                logger.error("A request for more could not be saved.")
                undo_request()
                await context.bot.send_message(chat_id, t(update, "generic_error"))
                return
            admin_text = (
                f"Support approval requested\n"
                f"User: {user_id}\n"
                f"Pack: {pack_key}\n"
                f"Bonus: +{pack['bonus']} / {pack['days']} days"
            )
            if auto:
                admin_text += f"\nApproves itself in {AUTO_APPROVE_MINUTES} min unless you answer."
            elif pack_key == AUTO_APPROVE_PACK and AUTO_APPROVE_MINUTES:
                admin_text += (f"\nWaits for you: this person had an automatic pack or a rejection "
                               f"in the last {AUTO_APPROVE_EVERY_DAYS} days.")
            # The admins next: the person is told "sent to the author" only
            # when the request has in fact reached somebody.
            delivered, msgs = 0, []
            for aid in ADMIN_USER_IDS:
                try:
                    sent = await context.bot.send_message(
                        chat_id=int(aid),
                        text=admin_text,
                        reply_markup=_build_support_admin_keyboard(user_id, pack_key, ui_lang, asked_at),
                    )
                    delivered += 1
                    if getattr(sent, "message_id", None) is not None:
                        msgs.append(f"{int(aid)}:{sent.message_id}")
                except Exception as ex:
                    logger.warning(f"support admin notify failed ({aid}): {ex!r}")
            if not delivered:
                undo_request()
                logger.error("A request for more requests reached no admin.")
                await context.bot.send_message(chat_id, t(update, "generic_error"))
                return
            user_store.set_request(user_id, pack_key, asked_at, auto, ",".join(msgs))
            log_growth_event(user_id, event_type="support_request_created",
                             source=f"{pack_key}:auto" if auto else pack_key)
            if auto:
                _start_auto_approval(context.bot, user_id, ui_lang)     # before the send: it may raise
            await context.bot.send_message(chat_id, _request_sent_text(ui_lang, auto))
            return

        snap = _grant_bonus_credits(user_id, bonus=pack["bonus"], days=pack["days"])
        log_growth_event(user_id, event_type="support_bonus_granted", source=pack_key)
        await context.bot.send_message(
            update.effective_chat.id,
            t(update, "support_bonus_activated").format(
                bonus=pack["bonus"],
                bonus_until=(snap["bonus_until"] or "-"),
            ),
        )
        await context.bot.send_message(
            update.effective_chat.id,
            t(
                update,
                "limits_status",
                free_left=snap["free_left"],
                free_total=snap["free_total"],
                bonus_left=snap["bonus_credits"],
                bonus_until=(snap["bonus_until"] or "-"),
            ),
        )


async def on_support_admin_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await _answer_callback(query)
    if not _is_admin(update):
        await context.bot.send_message(update.effective_chat.id, t(update, "help"))
        return
    parts = (query.data or "").split(":")
    if len(parts) not in (5, 6) or parts[0] != "supadm":
        return
    action, user_id_str, pack_key, ui_lang = parts[1], parts[2], parts[3], parts[4]
    asked_at = _to_int(parts[5], 0) if len(parts) == 6 else 0   # 0: a message from before 2026-12-31
    pack = SUPPORT_PACKS.get(pack_key)
    if not pack:
        return
    try:
        target_user_id = int(user_id_str)
    except ValueError:
        return

    if action not in ("approve", "reject"):
        return
    key = _request_key(query)
    answered = _closed_requests.get(key)
    if answered:
        # A repeated tap on a request that has its verdict. If the buttons are
        # still there, the first edit failed: write the verdict again.
        try:
            await query.edit_message_text(answered)
        except Exception as ex:
            logger.info(f"A repeated tap on an answered request: {ex!r}")
        return

    row = user_store.get_user(target_user_id) or {}
    if not user_store.last_read_ok:
        # Unknown is not "nothing waits": the buttons stay.
        await context.bot.send_message(update.effective_chat.id,
                                       "The storage did not answer. Tap again in a minute.")
        return
    ui_lang = _stored_ui_lang(row, ui_lang)     # the button holds the language of the day it was made
    waiting = _stored_request(row)
    if not waiting or waiting["pack"] != pack_key or (asked_at and waiting["at"] != asked_at):
        # This request does not wait: it approved itself, or it was answered
        # from another message and this process no longer remembers (a
        # restart), or the person has asked anew since. Giving the bonus here
        # could give it twice.
        text = f"No open request: user {target_user_id}, pack {pack_key}."
        _remember_closed_request(key, text)
        try:
            await query.edit_message_text(text)
        except Exception as ex:
            logger.info(f"A tap on a request that no longer waits: {ex!r}")
        return

    async def close_request(verdict: str) -> None:
        # The admin's message loses its buttons before anything is sent to the
        # person. A person who blocked the bot cannot be written to; if that
        # error left the buttons in place, a second tap on Approve would give
        # the bonus a second time.
        text = f"{verdict}: user {target_user_id}, pack {pack_key}."
        _remember_closed_request(key, text)
        user_store.set_request(target_user_id, "", 0, False, "")    # answered: the person may ask again
        try:
            await query.edit_message_text(text)
        except Exception as ex:
            logger.warning(f"support request: the admin's message was not edited: {ex!r}")

    if action == "approve":
        # _load_quota also drops an expired bonus, as the grant will.
        if _load_quota(target_user_id).get("unlimited"):
            await close_request("Nothing to add, unlimited already")
            return
        # The store logs a failed write and goes on, so "Approved" could stand
        # over a bonus that was never saved. Count what is stored before and
        # after; when the bonus is not there, the request stays open with its
        # buttons and the admin is told to tap again.
        had = _stored_bonus(target_user_id)
        if not user_store.last_read_ok:
            await context.bot.send_message(update.effective_chat.id,
                                           "The storage did not answer. Tap again in a minute.")
            return
        snap = _grant_bonus_credits(target_user_id, bonus=pack["bonus"], days=pack["days"])
        got = _stored_bonus(target_user_id)
        if not user_store.last_read_ok:
            # Unknown, and a second tap could give the bonus twice: say so.
            logger.error("An approved bonus could not be checked; the request stays open.")
            await context.bot.send_message(
                update.effective_chat.id,
                "The storage did not answer the check: the bonus may already be saved. "
                "Ask the person to send /limits before you tap Approve again.")
            return
        if got < had + pack["bonus"]:
            logger.error("An approved bonus was not saved; the request stays open.")
            await context.bot.send_message(
                update.effective_chat.id,
                "Not saved: the storage did not take the bonus. Tap Approve again in a minute.")
            return
        if waiting["auto"]:
            # This period's automatic pack, given by hand: the next request
            # waits for an admin. Written before the request is cleared, so a
            # clear that fails cannot let the timer give a pack on top.
            user_store.set_auto_approved(target_user_id, _now_ts())
        log_growth_event(target_user_id, event_type="support_bonus_granted", source=f"admin:{pack_key}")
        await close_request("Approved")
        try:
            await context.bot.send_message(
                target_user_id,
                t_lang(ui_lang, "support_bonus_activated").format(
                    bonus=pack["bonus"],
                    bonus_until=(snap["bonus_until"] or "-"),
                )
            )
            await context.bot.send_message(
                target_user_id,
                t_lang(
                    ui_lang,
                    "limits_status",
                    free_left=snap["free_left"],
                    free_total=snap["free_total"],
                    bonus_left=snap["bonus_credits"],
                    bonus_until=(snap["bonus_until"] or "-"),
                )
            )
        except Exception as ex:
            logger.warning(f"support request approved, but the person could not be told: {ex!r}")
        return

    if action == "reject":
        # A rejection holds: for thirty days no request of this person, for
        # any pack, approves itself. Read back, because a rejection that was
        # not saved would be undone by the person's next tap.
        now = _now_ts()
        user_store.set_auto_approved(target_user_id, now)
        marked = user_store.get_user(target_user_id) or {}
        if not user_store.last_read_ok or _to_int(marked.get("auto_at"), 0) != now:
            logger.error("A rejection was not saved; the request stays open.")
            await context.bot.send_message(
                update.effective_chat.id,
                "Not saved: the storage did not take the rejection. Tap Reject again in a minute.")
            return
        log_growth_event(target_user_id, event_type="support_request_rejected", source=f"admin:{pack_key}")
        await close_request("Rejected")
        try:
            await context.bot.send_message(target_user_id, t_lang(ui_lang, "support_request_rejected"))
        except Exception as ex:
            logger.warning(f"support request rejected, but the person could not be told: {ex!r}")


def _build_unlimited_list(ui_chrome: bool = True):
    """Return (text, keyboard) listing store-granted unlimited users with revoke buttons.

    Note: IDs granted via the ADMIN_USER_IDS / UNLIMITED_USER_IDS env vars are also
    unlimited but are not listed here — they're managed by deployment config, not buttons.
    """
    try:
        ids = list(user_store.list_unlimited_users())
    except Exception as ex:
        logger.warning(f"list_unlimited_users failed: {ex!r}")
        ids = []
    rows = [[InlineKeyboardButton(f"🚫 Revoke {uid}", callback_data=f"unlim:revoke:{uid}")]
            for uid in ids]
    if ids:
        text = "♾ Unlimited users (tap to revoke):\n" + "\n".join(f"• {u}" for u in ids)
    else:
        text = "♾ No unlimited users granted yet."
    if ui_chrome:
        text += "\n\nGrant access with:  /unlimited <user_id>"
    return text, (InlineKeyboardMarkup(rows) if rows else None)


async def unlimited_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Admin-only: grant/list unlimited (no-limit) access. /unlimited <id> grants;
    /unlimited alone lists current grants with inline revoke buttons."""
    if not _is_admin(update):
        await update.message.reply_text(t(update, "help"))
        return
    arg = context.args[0].strip() if context.args else ""
    if arg:
        if not arg.isdigit():
            await update.message.reply_text("Usage: /unlimited <numeric user_id>")
            return
        try:
            user_store.set_unlimited(int(arg), True)
        except Exception as ex:
            logger.warning(f"set_unlimited grant failed: {ex!r}")
            await update.message.reply_text("⚠️ Failed to grant, try again.")
            return
        log_growth_event(int(arg), event_type="unlimited_granted", source="admin")
        await update.message.reply_text(
            f"✅ Unlimited access granted to {arg}.",
            reply_markup=InlineKeyboardMarkup([[
                InlineKeyboardButton(f"🚫 Revoke {arg}", callback_data=f"unlim:revoke:{arg}")
            ]]),
        )
        return
    text, kb = _build_unlimited_list()
    await update.message.reply_text(text, reply_markup=kb)


async def on_unlimited_admin_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await _answer_callback(query)
    if not _is_admin(update):
        await context.bot.send_message(update.effective_chat.id, t(update, "help"))
        return
    parts = (query.data or "").split(":")
    if len(parts) != 3 or parts[0] != "unlim" or not parts[2].isdigit():
        return
    action, uid = parts[1], parts[2]
    on = (action == "grant")
    try:
        user_store.set_unlimited(int(uid), on)
    except Exception as ex:
        logger.warning(f"set_unlimited toggle failed: {ex!r}")
        await _answer_callback(query, "Failed, try again.", show_alert=True)
        return
    log_growth_event(int(uid), event_type=("unlimited_granted" if on else "unlimited_revoked"),
                     source="admin")
    text, kb = _build_unlimited_list()
    await query.edit_message_text(text, reply_markup=kb)


async def feedback_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    text = " ".join(context.args).strip() if context.args else ""
    if text:
        await _save_feedback(update, context, text)
    else:
        try:
            user_store.set_awaiting_feedback(update.effective_user.id, True)
        except Exception as ex:
            logger.warning(f"set_awaiting_feedback failed: {ex!r}")
        await update.message.reply_text(t(update, "feedback_prompt"))


async def _save_feedback(update: Update, context: ContextTypes.DEFAULT_TYPE, text: str) -> None:
    user = update.effective_user
    ui_lang = resolve_ui_lang(update)
    try:
        user_store.add_feedback(user.id, user.username or user.full_name, ui_lang, text[:4000])
    except Exception as ex:
        logger.warning(f"store feedback failed: {ex!r}")
    log_feedback(user.id, ui_lang, text)
    logger.info(f"Feedback received from user {user.id}")
    await update.message.reply_text(t(update, "feedback_thanks"))


async def on_text_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Capture feedback when it's awaited; otherwise gently nudge with the help text.

    The "awaiting" flag lives in storage (not in-memory user_data) so it survives
    scale-to-zero and webhook routing to a different replica between the /feedback
    prompt and the user's reply.
    """
    user_id = update.effective_user.id
    awaiting = False
    try:
        aw = int(user_store.get_user(user_id).get("awaiting_fb") or 0)
        awaiting = aw > 0 and (int(time.time()) - aw) < FEEDBACK_WAIT_WINDOW_SEC
    except Exception as ex:
        logger.warning(f"awaiting_fb check failed: {ex!r}")
    if awaiting:
        text = (update.message.text or "").strip()
        if text:
            try:
                user_store.set_awaiting_feedback(user_id, False)
            except Exception as ex:
                logger.warning(f"clear awaiting_fb failed: {ex!r}")
            await _save_feedback(update, context, text)
            return
    # Also clears the legacy 1/2/3 language reply-keyboard if the user still has it
    # (tapping those stale buttons sends plain text and lands here).
    await update.message.reply_text(t(update, "help"), reply_markup=ReplyKeyboardRemove())


async def feedback_recent_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Owner-only: show the latest feedback. Enabled by the ADMIN_USER_IDS env var."""
    if not _is_admin(update):
        await update.message.reply_text(t(update, "help"))
        return
    items = user_store.list_recent_feedback(10)
    if not items:
        await update.message.reply_text("No feedback yet.")
        return
    lines = [
        f"• [{e.get('ui_lang', '?')}] @{e.get('username', '')} ({e.get('user_id', '')}): {e.get('text', '')}"
        for e in items
    ]
    await update.message.reply_text(("🗒 Recent feedback:\n\n" + "\n\n".join(lines))[:4000])


async def feedback_stats_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Owner-only: aggregate counts over stored feedback (no LLM, instant)."""
    if not _is_admin(update):
        await update.message.reply_text(t(update, "help"))
        return
    items = user_store.list_recent_feedback(500)
    if not items:
        await update.message.reply_text("No feedback yet.")
        return
    by_lang = defaultdict(int)
    by_day = defaultdict(int)
    users = set()
    for e in items:
        users.add(str(e.get("user_id", "")))
        by_lang[e.get("ui_lang") or "?"] += 1
        created = e.get("created")
        if created:
            try:
                day = time.strftime("%Y-%m-%d", time.gmtime(int(created) / 1000))
                by_day[day] += 1
            except (ValueError, TypeError, OSError):
                pass
    lang_line = ", ".join(f"{k}:{v}" for k, v in sorted(by_lang.items(), key=lambda x: -x[1]))
    day_lines = "\n".join(f"  {d}: {c}" for d, c in sorted(by_day.items(), reverse=True)[:7])
    msg = (
        f"📊 Feedback stats\n\n"
        f"Total: {len(items)}\n"
        f"Unique users: {len(users)}\n\n"
        f"By UI language: {lang_line}\n\n"
        f"By day (last 7):\n{day_lines or '  —'}"
    )
    await update.message.reply_text(msg[:4000])


async def feedback_digest_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Owner-only: cluster feedback into prioritized improvement tasks via Claude."""
    if not _is_admin(update):
        await update.message.reply_text(t(update, "help"))
        return
    items = user_store.list_recent_feedback(300)
    await update.message.reply_text("⏳ Готовлю разбор фидбека…")
    import feedback_ai
    try:
        digest = await asyncio.to_thread(feedback_ai.generate_digest, items)
    except Exception as ex:
        logger.warning(f"feedback_digest failed: {ex!r}")
        digest = None
    if digest is None:
        await update.message.reply_text(
            "⚠️ Разбор недоступен: не настроен ANTHROPIC_API_KEY (или сбой API). "
            "Сырой фидбек смотри через /feedback_recent."
        )
        return
    for i in range(0, len(digest), 4000):
        await update.message.reply_text(digest[i:i + 4000])

# --- Main entrypoint ---
async def _set_bot_descriptions(bot) -> None:
    """Set the localized bot profile description (shown before a user taps Start)
    and the short description, for each supported UI language."""
    try:
        await bot.set_my_description(MESSAGES["en"]["bot_description"])
        await bot.set_my_short_description(MESSAGES["en"]["bot_short_description"])
        for lang in MESSAGES:
            await bot.set_my_description(MESSAGES[lang]["bot_description"], language_code=lang)
            await bot.set_my_short_description(MESSAGES[lang]["bot_short_description"], language_code=lang)
    except Exception as ex:
        logger.warning(f"set_my_description failed: {ex!r}")


async def _set_localized_menus(bot) -> None:
    """The default command menu of each interface language. A chat with a menu
    of its own (a chosen language) is not affected by these."""
    for lang in MESSAGES:
        try:
            await bot.set_my_commands(_public_commands(lang), language_code=lang)
        except Exception as ex:
            logger.warning(f"set_my_commands ({lang}) failed: {ex!r}")


_startup_tasks = set()


async def _post_init(application) -> None:
    """Register the slash-command menu so /language is discoverable, and set the
    per-language menus and the bot descriptions in the background (they aren't
    needed to serve requests, so we don't block cold-start readiness on them)."""
    # Which bot answers in which environment: dev and prod are different bots,
    # and the username is the only way to tell them apart from a Telegram client.
    logger.info(f"Bot @{application.bot.username} is up (env={BOT_ENV})")
    try:
        await application.bot.set_my_commands(_public_commands(DEFAULT_UI_LANG))
    except Exception as ex:
        logger.warning(f"set_my_commands failed: {ex!r}")
    # Before the menu became the same for everybody (MENU_COMMANDS), every start
    # gave each admin's chat a menu of its own, with the admin's commands in it;
    # prod ran that code until this one. A chat's menu wins over the menu of a language,
    # and nothing else would take that one away: _heal_chat_menu looks only at a
    # person who chose a language or has a stored signature, and an admin from
    # before /interface has neither. So each start puts an admin's chat where
    # everybody's is: the menu of the language they chose, or none of its own.
    for uid in ADMIN_USER_IDS:
        try:
            user_id = int(uid)
            row = user_store.get_user_quick(user_id) or {}
            if not user_store.last_read_ok:
                # Telegram keeps the menu of the last start. Taking it away on
                # an answer that did not come would drop a chosen language.
                continue
            chosen = str(row.get("ui_lang") or "")
            if chosen not in MESSAGES:
                chosen = ""
            commands, sig = _chat_menu(chosen, chosen)
            await _set_chat_menu(application.bot, user_id, user_id, commands, sig)
        except Exception as ex:
            logger.warning(f"The command menu of admin {uid} was not set: {ex!r}")

    async def later():
        await _set_localized_menus(application.bot)
        await _set_bot_descriptions(application.bot)

    task = asyncio.create_task(later())
    _startup_tasks.add(task)
    task.add_done_callback(_startup_tasks.discard)


def main() -> None:
    app = (
        ApplicationBuilder()
        .token(TELEGRAM_API_TOKEN)
        .read_timeout(60)
        .write_timeout(60)
        .connect_timeout(15)
        .post_init(_post_init)
        .build()
    )
    # Runs before everything (group=-1): drop duplicate webhook re-deliveries,
    # then note the person's interface language.
    app.add_handler(TypeHandler(Update, _before_update), group=-1)
    app.add_error_handler(_on_error)
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("help", help_command))
    app.add_handler(CommandHandler("limits", limits_command))
    app.add_handler(CommandHandler("donate", support_command))
    app.add_handler(CommandHandler("language", language_command))
    app.add_handler(CommandHandler("interface", interface_command))
    app.add_handler(CommandHandler("feedback", feedback_command))
    app.add_handler(CommandHandler("unlimited", unlimited_command))
    app.add_handler(CommandHandler("feedback_recent", feedback_recent_command))
    app.add_handler(CommandHandler("feedback_stats", feedback_stats_command))
    app.add_handler(CommandHandler("feedback_digest", feedback_digest_command))
    # New messages only. An edited caption or text arrives as an update with no
    # `message`, and both handlers read `update.message`.
    new_message = filters.UpdateType.MESSAGE
    app.add_handler(MessageHandler(new_message & (filters.Document.ALL | filters.PHOTO), handle_file))
    app.add_handler(MessageHandler(new_message & filters.TEXT & ~filters.COMMAND, on_text_message))
    app.add_handler(CallbackQueryHandler(on_onboarding_callback, pattern=r"^onb:"))
    app.add_handler(CallbackQueryHandler(on_precost_callback, pattern=r"^pre:"))
    app.add_handler(CallbackQueryHandler(on_support_callback, pattern=r"^sup:"))
    app.add_handler(CallbackQueryHandler(on_support_admin_callback, pattern=r"^supadm:"))
    app.add_handler(CallbackQueryHandler(on_unlimited_admin_callback, pattern=r"^unlim:"))
    app.add_handler(CallbackQueryHandler(on_setlang_callback, pattern=r"^setlang:"))
    app.add_handler(CallbackQueryHandler(on_language_callback, pattern=r"^lang:"))
    app.add_handler(CallbackQueryHandler(on_interface_callback, pattern=r"^uilang:"))

    if WEBHOOK_URL:
        logger.info(f"Starting in webhook mode, port 8000")
        app.run_webhook(
            listen="0.0.0.0",
            port=8000,
            url_path=TELEGRAM_API_TOKEN,
            webhook_url=f"{WEBHOOK_URL}/{TELEGRAM_API_TOKEN}",
            secret_token=WEBHOOK_SECRET or None,
        )
    else:
        logger.info("Starting in polling mode")
        app.run_polling()

if __name__ == "__main__":
    main()