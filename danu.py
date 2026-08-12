# ================================
# 🎬 БОТ "Выбери фильм на вечер"
# ================================

import asyncio
import json
import os
import random
import re
import uuid
from urllib.parse import quote
from aiogram import Bot, Dispatcher, F
from aiogram.types import (
    Message, CallbackQuery, InlineQuery,
    ReplyKeyboardMarkup, KeyboardButton,
    InlineKeyboardMarkup, InlineKeyboardButton,
    InputMediaPhoto,
    InlineQueryResultArticle, InlineQueryResultPhoto,
    InputTextMessageContent,
)
from aiogram.filters import Command, CommandObject
from dotenv import load_dotenv
load_dotenv()  # загружает переменные окружения из .env, если есть
TOKEN = os.getenv("TOKEN")
# ============================================================
# 🔑 ТОКЕН БОТА — вставь сюда токен, который выдал @BotFather
# (у него же командой /newbot). Просто замени строку ниже.
# ============================================================
if not TOKEN:
    raise RuntimeError(
        "Ты не вставил токен! Проверь файл .env."
    )

# ============================================================
# 🤖 ИИ-ПОМОЩНИК ПО ФИЛЬМАМ (на базе Google Gemini — бесплатный тариф)
# Нужен ключ GEMINI_API_KEY в .env (получить бесплатно на aistudio.google.com,
# без привязки карты). Если ключа нет — кнопка ИИ-помощника просто вежливо
# скажет, что функция временно недоступна, остальной бот работает как обычно.
# ============================================================
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY")
AI_MODEL = "gemini-2.5-flash-lite"  # выше бесплатный лимит запросов в минуту, чем у обычной Flash

gemini_client = None
gemini_types = None
if GEMINI_API_KEY:
    try:
        from google import genai as _genai
        from google.genai import types as gemini_types
        gemini_client = _genai.Client(api_key=GEMINI_API_KEY)
    except ImportError:
        print("[AI] Библиотека 'google-genai' не установлена. Установи: pip install google-genai")

# Твой Telegram ID (узнать у @userinfobot) — нужен только для команды /stats.
# Если не хочешь эту команду — просто оставь как есть, ничего не сломается.
ADMIN_ID = None  # например: ADMIN_ID = "123456789"

# ============================================================
# 👤 ПРОФИЛЬ ПОЛЬЗОВАТЕЛЯ — имя + любимый цвет, хранится в JSON
# ============================================================

USER_DATA_FILE      = "user.json"
FAVORITES_FILE       = "favorites.json"
RATINGS_FILE          = "ratings.json"
REFERRALS_FILE        = "referrals.json"
STATS_FILE            = "stats.json"

user_data: dict        = {}   # {user_id: {"name":..., "color":...}}
favorites: dict         = {}   # {user_id: [title, ...]}
ratings: dict            = {}   # {title: {user_id: score}}
referrals: dict           = {}   # {user_id: {"invited_by": id|None, "invited_count": int}}
stats: dict                = {}   # {"total_users": int, "seen_ids": [...]}  (seen_ids kept small via set on load)

awaiting_profile: dict = {}
last_shown: dict        = {}

# --- состояние ИИ-помощника ---
ai_mode: set            = set()   # {user_id, ...} — кто сейчас в режиме диалога с ИИ
ai_history: dict        = {}      # {user_id: [{"role": "user"/"assistant", "content": str}, ...]}
AI_MAX_HISTORY_MESSAGES = 12      # сколько последних сообщений держим в контексте (память диалога)


def _load_json(path: str, default):
    if os.path.exists(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                return json.load(f)
        except (json.JSONDecodeError, OSError) as e:
            print(f"[LOAD FAIL] {path}: {e}")
    return default


def _save_json(path: str, data):
    try:
        with open(path, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
    except OSError as e:
        print(f"[SAVE FAIL] {path}: {e}")


def load_data():
    """Загружает все персистентные данные бота при старте."""
    global user_data, favorites, ratings, referrals, stats
    user_data  = _load_json(USER_DATA_FILE, {})
    favorites  = _load_json(FAVORITES_FILE, {})
    ratings    = _load_json(RATINGS_FILE, {})
    referrals  = _load_json(REFERRALS_FILE, {})
    stats      = _load_json(STATS_FILE, {"total_users": 0, "seen_ids": []})


def save_profiles():
    _save_json(USER_DATA_FILE, user_data)

def save_favorites():
    _save_json(FAVORITES_FILE, favorites)

def save_ratings():
    _save_json(RATINGS_FILE, ratings)

def save_referrals():
    _save_json(REFERRALS_FILE, referrals)

def save_stats():
    _save_json(STATS_FILE, stats)


def register_user_if_new(user_id: int) -> bool:
    """Считает уникальных пользователей бота. Возвращает True, если юзер новый."""
    uid = str(user_id)
    if uid in stats.get("seen_ids", []):
        return False
    stats.setdefault("seen_ids", []).append(uid)
    stats["total_users"] = len(stats["seen_ids"])
    save_stats()
    return True


def get_avg_rating(title: str):
    scores = list(ratings.get(title, {}).values())
    if not scores:
        return None
    return round(sum(scores) / len(scores), 1), len(scores)

# ============================================================
# 🆕 Новые фильмы (добавлены по запросу) — используем ссылки-поиск
# вместо точных ID, потому что точный YouTube video ID и Kinopoisk
# film ID для новых тайтлов нельзя было надёжно проверить — а битая
# ссылка хуже честной ссылки на поиск. Постер — плейсхолдер с
# названием фильма, гарантированно открывается (не 404).
# Чтобы заменить на настоящие постеры/ID — просто отредактируй
# поля "poster"/"trailer"/"watch" у нужного фильма ниже.
# ============================================================
def _film(title: str, year: int, rating: float, desc: str) -> dict:
    return {
        "title": title,
        "year": year,
        "rating": rating,
        "desc": desc,
        "trailer": f"https://www.youtube.com/results?search_query={quote(title + ' трейлер ' + str(year))}",
        "watch": f"https://www.kinopoisk.ru/index.php?kp_query={quote(title)}",
        "poster": f"https://placehold.co/500x750/1a1a2e/f5f5f5.png?text={quote(title.replace(' ', '+'))}",
    }

# ============================================================
# 🎬 БАЗА ФИЛЬМОВ — по жанрам
# ============================================================
MOVIES = {
    "🍿 Комедия": [
        {"title": "Джентльмены",          "year": 2019, "rating": 7.9, "desc": "Наркобарон продаёт бизнес в Лондоне — цепочка хаоса и интриг от Гая Ричи.",              "trailer": "https://youtu.be/Ify9S7hj480",  "watch": "https://www.kinopoisk.ru/film/1143242/", "poster": "https://image.tmdb.org/t/p/w780/qBWJJHMZJzCeWIAVMkuqFSnrLLx.jpg"},
        {"title": "Большой Лебовски",     "year": 1998, "rating": 8.1, "desc": "Ленивый «Чувак» втянут в запутанное дело о похищении. Абсурд от братьев Коэн.",          "trailer": "https://youtu.be/cd-go0oBF4Y",  "watch": "https://www.kinopoisk.ru/film/4534/",    "poster": "https://image.tmdb.org/t/p/w780/d4DRjCdpNzaGHS9oLfWiRPEeHpo.jpg"},
        {"title": "Достать ножи",         "year": 2019, "rating": 7.9, "desc": "Детектив Бенуа Блан расследует гибель писателя. Элегантная головоломка для всей семьи.",  "trailer": "https://youtu.be/qGqiHJTsRkQ",  "watch": "https://www.kinopoisk.ru/film/1166944/", "poster": "https://image.tmdb.org/t/p/w780/pThyQovXQrws2Y4oBDNHBDs6pO8.jpg"},
        {"title": "Суперплохие",          "year": 2007, "rating": 7.6, "desc": "Два неловких старшеклассника пытаются попасть на вечеринку. Культовая молодёжная комедия.", "trailer": "https://youtu.be/4eGnzSuCVMM", "watch": "https://www.kinopoisk.ru/film/278618/",  "poster": "https://image.tmdb.org/t/p/w780/ek8e8txUyUwd2BNqj6lMEYRFHfK.jpg"},
        {"title": "Однажды в Голливуде",  "year": 2019, "rating": 7.6, "desc": "Тарантино о закате золотой эпохи Голливуда. Ностальгия, юмор и неожиданная развязка.",    "trailer": "https://youtu.be/ELeMaP8EPAA",  "watch": "https://www.kinopoisk.ru/film/1143034/", "poster": "https://image.tmdb.org/t/p/w780/8j58iEBw9pOXFD2L0nt0ZXeHviB.jpg"},
        {"title": "Дедпул",               "year": 2016, "rating": 8.0, "desc": "Наёмник с регенерацией и острым языком мстит злодею. Самый смешной супергеройский фильм.", "trailer": "https://youtu.be/9vfFMu8xFJY",  "watch": "https://www.kinopoisk.ru/film/843672/",  "poster": "https://image.tmdb.org/t/p/w780/inVq3FRqcYIRl2la8iZikYYxFNR.jpg"},
        {"title": "Достать ножи 2",       "year": 2022, "rating": 7.1, "desc": "Блан расследует убийство на частном острове миллиардера. Ещё умнее и смешнее первой части.", "trailer": "https://youtu.be/8AZoFm4pOqY", "watch": "https://www.kinopoisk.ru/film/4472644/", "poster": "https://image.tmdb.org/t/p/w780/vSRzsHMrwapOLRGJdekMCTCNAoG.jpg"},
        {"title": "Волк с Уолл-стрит",    "year": 2013, "rating": 8.2, "desc": "Реальная история брокера-мошенника, который жил на полную катушку. Скорсезе на пике.",     "trailer": "https://youtu.be/iszwuX1AK6A",  "watch": "https://www.kinopoisk.ru/film/714921/",  "poster": "https://image.tmdb.org/t/p/w780/34m2tygAYBGqA9MXKhRDtzOd4VR.jpg"},
        _film("Отель «Гранд Будапешт»", 2014, 8.1, "Легендарный консьерж элитного европейского отеля и его протеже впутываются в кражу бесценной картины. Уэс Андерсон в своей самой стильной форме."),
        _film("Мальчишник в Вегасе", 2009, 7.5, "Друзья теряют жениха после мальчишника в Вегасе и по кусочкам восстанавливают безумную ночь."),
        _film("Тупой и ещё тупее", 1994, 7.2, "Два простодушных друга отправляются через всю страну вернуть чемодан с деньгами. Культовая абсурдная комедия."),
        _film("Стажёр", 2015, 7.9, "70-летний пенсионер устраивается стажёром в модный стартап и переворачивает офисную жизнь. Тёплая комедия о поколениях."),
        _film("Игра на понижение", 2015, 7.8, "Несколько финансистов предугадывают крах ипотечного рынка 2008 года и ставят против системы. Едко и смешно про серьёзные вещи."),
    ],
    "😱 Ужасы": [
        {"title": "Реинкарнация",         "year": 2018, "rating": 7.3, "desc": "После смерти бабушки семья раскрывает жуткие тайны своего наследия. Лучший хоррор за 10 лет.", "trailer": "https://youtu.be/V6wWKNij_1M", "watch": "https://www.kinopoisk.ru/film/1007353/", "poster": "https://image.tmdb.org/t/p/w780/lHV8HHlhwcWKSBhSMnPDVHDLnDM.jpg"},
        {"title": "Тихое место",          "year": 2018, "rating": 7.5, "desc": "Семья выживает в мире, где любой звук привлекает смертоносных монстров.",                    "trailer": "https://youtu.be/WR7cc5t7tv8",  "watch": "https://www.kinopoisk.ru/film/1038897/", "poster": "https://image.tmdb.org/t/p/w780/nAU74GmpUk7t5iklEp3bufwDq4n.jpg"},
        {"title": "Прочь",                "year": 2017, "rating": 7.7, "desc": "Парень едет знакомиться с родителями девушки и понимает: здесь что-то страшно не так.",      "trailer": "https://youtu.be/DzfpyUB60YY",  "watch": "https://www.kinopoisk.ru/film/921746/",  "poster": "https://image.tmdb.org/t/p/w780/qDyVFAUHcgqMFyuPhILBPUoiSIb.jpg"},
        {"title": "Солнцестояние",        "year": 2019, "rating": 7.1, "desc": "Пара едет на фестиваль в Швецию — и попадает в языческий ад среди белого дня.",             "trailer": "https://youtu.be/1Vnghdsjmd0",  "watch": "https://www.kinopoisk.ru/film/1195156/", "poster": "https://image.tmdb.org/t/p/w780/7LEI8ulZzO5gy9Ww2NVCrKmHeDZ.jpg"},
        {"title": "Talk to Me",           "year": 2023, "rating": 7.1, "desc": "Подростки вызывают духов через забальзамированную руку. Хит A24 — реально страшный.",        "trailer": "https://youtu.be/k0KXRK-oFK4",  "watch": "https://www.kinopoisk.ru/film/5093555/", "poster": "https://image.tmdb.org/t/p/w780/6NbFMRJhXGnMPZBplECXiLdaGk8.jpg"},
        {"title": "Астрал",               "year": 2010, "rating": 7.2, "desc": "Мальчик впадает в кому и его душа застревает в тёмном потустороннем мире.",                  "trailer": "https://youtu.be/VkNbGORCZFs",  "watch": "https://www.kinopoisk.ru/film/560278/",  "poster": "https://image.tmdb.org/t/p/w780/bCCMOFKFiAFEFpbAuJn9BYWP3NU.jpg"},
        {"title": "Мы",                   "year": 2019, "rating": 6.8, "desc": "Семья сталкивается со своими жуткими двойниками. Джордан Пил снова взрывает жанр.",           "trailer": "https://youtu.be/hNCmb-4oSZc",  "watch": "https://www.kinopoisk.ru/film/1143127/", "poster": "https://image.tmdb.org/t/p/w780/ux2maFnMQe7Or5GZ7KRSPtfBBD.jpg"},
        {"title": "The Substance",        "year": 2024, "rating": 7.3, "desc": "Женщина принимает препарат, порождающий идеальную версию себя. Боди-хоррор без пощады.",      "trailer": "https://youtu.be/XTBSimFyuog",  "watch": "https://www.kinopoisk.ru/film/5299683/", "poster": "https://image.tmdb.org/t/p/w780/lqoMzCcZYEFK729d6qzt349fB4o.jpg"},
        _film("Оно", 2017, 7.3, "Дети маленького городка сталкиваются с древним злом, принимающим облик клоуна Пеннивайза. Экранизация Стивена Кинга."),
        _film("Заклятие", 2013, 7.5, "Семейная пара исследует паранормальные явления, охватившие ферму одной семьи. Основано на реальных делах Уорренов."),
        _film("Синистер", 2012, 6.8, "Писатель находит плёнки с записями жутких убийств в доме, куда переехала его семья."),
        _film("Ведьма", 2015, 6.8, "Семья пуритан в лесах Новой Англии XVII века сталкивается со сверхъестественным злом. Медленный, давящий хоррор."),
        _film("Крик", 1996, 7.4, "Маньяк в маске терроризирует подростков маленького городка, отсылая к штампам слэшеров. Культовая классика жанра."),
    ],
    "🔥 Боевик": [
        {"title": "Джон Уик",                      "year": 2014, "rating": 7.4, "desc": "Бывший киллер мстит за убийство своей собаки. Лучшие боевые сцены в истории кино.",       "trailer": "https://youtu.be/2AUmvWm5ZDQ",  "watch": "https://www.kinopoisk.ru/film/714888/",  "poster": "https://image.tmdb.org/t/p/w780/fZPSd91yGE9fCcCe6OoQr6E3Bev.jpg"},
        {"title": "Безумный Макс: Дорога ярости",  "year": 2015, "rating": 8.1, "desc": "Весь фильм — одна безостановочная погоня по постапокалиптической пустыне.",               "trailer": "https://youtu.be/hEJnMQG9ev8",  "watch": "https://www.kinopoisk.ru/film/745081/",  "poster": "https://image.tmdb.org/t/p/w780/8tZYtuWezp8JbcsvHYO0O46tFbo.jpg"},
        {"title": "Темный рыцарь",                 "year": 2008, "rating": 9.0, "desc": "Бэтмен против Джокера — хаотичного злодея без мотивов и правил. Шедевр Нолана.",          "trailer": "https://youtu.be/EXeTwQWrcwY",  "watch": "https://www.kinopoisk.ru/film/288027/",  "poster": "https://image.tmdb.org/t/p/w780/qJ2tW6WMUDux911r6m7haRef0WH.jpg"},
        {"title": "Начало",                        "year": 2010, "rating": 8.8, "desc": "Вор проникает в сны людей чтобы внедрить идею. Самый умный экшен всех времён.",            "trailer": "https://youtu.be/YoHD9XEInc0",  "watch": "https://www.kinopoisk.ru/film/447301/",  "poster": "https://image.tmdb.org/t/p/w780/oYuLEt3zVCKq57qu2F8dT7NIa6f.jpg"},
        {"title": "Интерстеллар",                  "year": 2014, "rating": 8.6, "desc": "Астронавты летят через червоточину искать новый дом для человечества. Нолан и космос.",   "trailer": "https://youtu.be/zSWdZVtXT7E",  "watch": "https://www.kinopoisk.ru/film/258687/",  "poster": "https://image.tmdb.org/t/p/w780/gEU2QniE6E77NI6lCU6MxlNBvIx.jpg"},
        {"title": "Топ Ган: Мэверик",              "year": 2022, "rating": 8.2, "desc": "Мэверик возвращается в небо. Лучший экшен-блокбастер за 20 лет — адреналин зашкаливает.", "trailer": "https://youtu.be/qSqVVswa420",  "watch": "https://www.kinopoisk.ru/film/523047/",  "poster": "https://image.tmdb.org/t/p/w780/62HCnUTziyWcpDaBO2i1DX17ljH.jpg"},
        {"title": "Джон Уик 4",                    "year": 2023, "rating": 7.7, "desc": "Джон Уик против всего мира. Самая грандиозная часть серии с боями в Париже.",             "trailer": "https://youtu.be/qEVUtrk8_B4",  "watch": "https://www.kinopoisk.ru/film/4439851/", "poster": "https://image.tmdb.org/t/p/w780/vZloFAK7NmvMGKE7VkF5UHaz0I.jpg"},
        {"title": "Дюна: Часть вторая",            "year": 2024, "rating": 8.5, "desc": "Пол Атрейдес поднимается к власти на Арракисе. Самая грандиозная фантастика нашего времени.", "trailer": "https://youtu.be/Way9Dexny3w", "watch": "https://www.kinopoisk.ru/film/5006/",    "poster": "https://image.tmdb.org/t/p/w780/1pdfLvkbY9ohJlCjQH2CZjjYVvJ.jpg"},
        _film("Гладиатор", 2000, 8.5, "Преданный римский полководец становится гладиатором и идёт против императора-убийцы. Эпик Ридли Скотта."),
        _film("Матрица", 1999, 8.7, "Хакер узнаёт, что реальность — симуляция, и присоединяется к восстанию против машин. Революция жанра экшен."),
        _film("Миссия невыполнима: Смертельная расплата", 2023, 7.7, "Итан Хант охотится за ключом, способным остановить искусственный интеллект, угрожающий всему миру."),
        _film("Форсаж 7", 2015, 7.2, "Команда гонщиков мстит наёмному убийце, охотящемуся за ними по всему миру. Самая зрелищная часть франшизы."),
        _film("300 спартанцев", 2006, 7.7, "Триста спартанцев держат оборону против огромной персидской армии при Фермопилах. Стилизованный визуальный эпик."),
    ],
    "🧠 Детектив": [
        {"title": "Исчезнувшая",              "year": 2014, "rating": 8.1, "desc": "Жена пропала, все улики против мужа. Финчер держит в напряжении до последней секунды.",        "trailer": "https://youtu.be/pEBV_bHeHFo",  "watch": "https://www.kinopoisk.ru/film/714240/",  "poster": "https://image.tmdb.org/t/p/w780/fSRb7vyIP8rQpL05zELYLbWYOIE.jpg"},
        {"title": "Зодиак",                   "year": 2007, "rating": 7.7, "desc": "Журналист одержимо ищет маньяка Зодиак, терроризировавшего Сан-Франциско в 70-х.",            "trailer": "https://youtu.be/i-_8mXnANjA",  "watch": "https://www.kinopoisk.ru/film/247173/",  "poster": "https://image.tmdb.org/t/p/w780/bloFBQfyY73K8Po0RYiYcMq9LRF.jpg"},
        {"title": "Семь",                     "year": 1995, "rating": 8.6, "desc": "Детективы охотятся за маньяком, убивающим по мотивам смертных грехов. Финал — чистый шок.",   "trailer": "https://youtu.be/znmZoVkCjpI",  "watch": "https://www.kinopoisk.ru/film/7728/",    "poster": "https://image.tmdb.org/t/p/w780/6yoghtyTpznpBik8EngEmJskVY9.jpg"},
        {"title": "Джокер",                   "year": 2019, "rating": 8.4, "desc": "Происхождение Джокера как психологическая драма. Хоакин Феникс — лучшая роль десятилетия.",  "trailer": "https://youtu.be/zAGVQLHvwOY",  "watch": "https://www.kinopoisk.ru/film/1048334/", "poster": "https://image.tmdb.org/t/p/w780/udDclJoHjfjb8Ekgsd4FDteOkCU.jpg"},
        {"title": "Конклав",                  "year": 2024, "rating": 7.4, "desc": "Выборы нового Папы — под ватиканскими сводами клубится заговор. Саспенс в каждой сцене.",     "trailer": "https://youtu.be/NN0BKCD5VNE",  "watch": "https://www.kinopoisk.ru/film/5202466/", "poster": "https://image.tmdb.org/t/p/w780/m5HkEDcHr5wBDCGgxdGBPoNHFlF.jpg"},
        {"title": "Воспоминания об убийстве", "year": 2003, "rating": 8.1, "desc": "Реальная история первого серийного убийцы Кореи. Один из лучших детективов всех времён.",    "trailer": "https://youtu.be/pP7BAtENhWQ",  "watch": "https://www.kinopoisk.ru/film/78577/",   "poster": "https://image.tmdb.org/t/p/w780/fz6p2jCB4CAupNFuBfgFWlrWCvP.jpg"},
        {"title": "Олдбой",                   "year": 2003, "rating": 8.4, "desc": "Мужчина провёл 15 лет в заточении без причины. Корейский шедевр с шокирующей развязкой.",     "trailer": "https://youtu.be/2nYozPLpJRE",  "watch": "https://www.kinopoisk.ru/film/43878/",   "poster": "https://image.tmdb.org/t/p/w780/pWDtjs568ZfOTMDvtpIAZNMfaWB.jpg"},
        {"title": "Паразиты",                 "year": 2019, "rating": 8.5, "desc": "Бедная семья проникает в жизнь богачей. Оскар за лучший фильм — и это заслуженно.",            "trailer": "https://youtu.be/5xH0HfJHsaY",  "watch": "https://www.kinopoisk.ru/film/1200128/", "poster": "https://image.tmdb.org/t/p/w780/7IiTTgloJzvGI1TAYymCfbfl3vT.jpg"},
        _film("Молчание ягнят", 1991, 8.6, "Молодая агент ФБР консультируется с заключённым маньяком-психиатром, чтобы поймать другого серийного убийцу."),
        _film("Отступники", 2006, 8.5, "Полицейский под прикрытием в мафии и кротом мафии в полиции охотятся друг за другом, не зная правды. Скорсезе, Оскар за лучший фильм."),
        _film("Игра", 1997, 7.7, "Богатый бизнесмен получает необычный подарок на день рождения — участие в игре, стирающей грань между реальностью и постановкой."),
        _film("Малхолланд Драйв", 2001, 7.9, "Актриса после автокатастрофы теряет память, и вместе с новой знакомой пытается разгадать тайну своей личности. Дэвид Линч на пике сюрреализма."),
        _film("Основной инстинкт", 1992, 7.0, "Детектив расследует убийство рок-звезды и попадает под влияние харизматичной подозреваемой писательницы."),
    ],
}

ALL_MOVIES = [film for genre in MOVIES.values() for film in genre]


def pick_no_repeat(films: list, user_id: int, genre: str) -> dict:
    """Выбирает случайный фильм, исключая последний показанный в этом жанре."""
    last = last_shown.get(user_id, {}).get(genre)
    choices = [f for f in films if f["title"] != last] if len(films) > 1 else films
    film = random.choice(choices)
    last_shown.setdefault(user_id, {})[genre] = film["title"]
    return film

# ============================================================
# 🎯 ПОДБОРКА КРИТИКА — топовые новинки
# ============================================================
CRITIC_PICKS = {
    "😱 Жуткие ужасы": [
        {"title": "Talk to Me",    "year": 2023, "rating": 7.1, "desc": "Подростки вызывают духов через забальзамированную руку. Хит A24 — безжалостный и реально страшный.",         "trailer": "https://youtu.be/k0KXRK-oFK4",  "watch": "https://www.kinopoisk.ru/film/5093555/",  "poster": "https://image.tmdb.org/t/p/w780/6NbFMRJhXGnMPZBplECXiLdaGk8.jpg"},
        {"title": "Солнцестояние", "year": 2019, "rating": 7.1, "desc": "Пара едет на фестиваль в Швецию — и попадает в языческий ад среди белого дня. Ужас без темноты.",           "trailer": "https://youtu.be/1Vnghdsjmd0",  "watch": "https://www.kinopoisk.ru/film/1195156/",  "poster": "https://image.tmdb.org/t/p/w780/7LEI8ulZzO5gy9Ww2NVCrKmHeDZ.jpg"},
        {"title": "The Substance", "year": 2024, "rating": 7.3, "desc": "Женщина принимает препарат, порождающий идеальную версию себя. Боди-хоррор, от которого физически плохо.",   "trailer": "https://youtu.be/XTBSimFyuog",  "watch": "https://www.kinopoisk.ru/film/5299683/",  "poster": "https://image.tmdb.org/t/p/w780/lqoMzCcZYEFK729d6qzt349fB4o.jpg"},
        {"title": "Реинкарнация",  "year": 2018, "rating": 7.3, "desc": "Семейный траур превращается в нечто невыносимое. Лучший хоррор за 10 лет.",                                 "trailer": "https://youtu.be/V6wWKNij_1M",  "watch": "https://www.kinopoisk.ru/film/1007353/",  "poster": "https://image.tmdb.org/t/p/w780/lHV8HHlhwcWKSBhSMnPDVHDLnDM.jpg"},
        {"title": "Longlegs",      "year": 2024, "rating": 6.3, "desc": "Агент ФБР охотится на серийного убийцу со сверхъестественной связью с жертвами. Атмосфера давит с первых минут.", "trailer": "https://youtu.be/uT4BKnGgFZY", "watch": "https://www.kinopoisk.ru/film/5252412/", "poster": "https://image.tmdb.org/t/p/w780/sFGJTTILDr5IiJmFbBTgOjhOFaB.jpg"},
    ],
    "🔍 Подрывные триллеры": [
        {"title": "Все везде и сразу", "year": 2022, "rating": 7.8, "desc": "Женщина-иммигрант прыгает между мультивселенными. Безумно, смешно и неожиданно трогательно.",        "trailer": "https://youtu.be/wxN1T1uxQ2g",  "watch": "https://www.kinopoisk.ru/film/4374085/",  "poster": "https://image.tmdb.org/t/p/w780/w3LxiVYdWWRvEVdn5RYq6jIqkb1.jpg"},
        {"title": "Конклав",           "year": 2024, "rating": 7.4, "desc": "Выборы нового Папы — под ватиканскими сводами клубится заговор. Саспенс в каждой сцене.",           "trailer": "https://youtu.be/NN0BKCD5VNE",  "watch": "https://www.kinopoisk.ru/film/5202466/",  "poster": "https://image.tmdb.org/t/p/w780/m5HkEDcHr5wBDCGgxdGBPoNHFlF.jpg"},
        {"title": "Достать ножи 2",    "year": 2022, "rating": 7.1, "desc": "Детектив Бенуа Блан на острове миллиардера. Ещё умнее и смешнее первой части.",                       "trailer": "https://youtu.be/8AZoFm4pOqY",  "watch": "https://www.kinopoisk.ru/film/4472644/",  "poster": "https://image.tmdb.org/t/p/w780/vSRzsHMrwapOLRGJdekMCTCNAoG.jpg"},
        {"title": "Исчезнувшая",       "year": 2014, "rating": 8.1, "desc": "Жена пропала — каждые 20 минут меняешь мнение о том, кто виноват. Финчер на пике.",                   "trailer": "https://youtu.be/pEBV_bHeHFo",  "watch": "https://www.kinopoisk.ru/film/714240/",  "poster": "https://image.tmdb.org/t/p/w780/fSRb7vyIP8rQpL05zELYLbWYOIE.jpg"},
        {"title": "Джокер",            "year": 2019, "rating": 8.4, "desc": "Происхождение Джокера как психологическая драма. Хоакин Феникс — лучшая роль десятилетия.",           "trailer": "https://youtu.be/zAGVQLHvwOY",  "watch": "https://www.kinopoisk.ru/film/1048334/",  "poster": "https://image.tmdb.org/t/p/w780/udDclJoHjfjb8Ekgsd4FDteOkCU.jpg"},
    ],
    "🚀 Фантастика и экшен": [
        {"title": "Дюна: Часть вторая",              "year": 2024, "rating": 8.5, "desc": "Пол Атрейдес поднимается к власти на Арракисе. Грандиознейшая фантастика нашего времени.", "trailer": "https://youtu.be/Way9Dexny3w",  "watch": "https://www.kinopoisk.ru/film/5006/",    "poster": "https://image.tmdb.org/t/p/w780/1pdfLvkbY9ohJlCjQH2CZjjYVvJ.jpg"},
        {"title": "Оппенгеймер",                     "year": 2023, "rating": 8.9, "desc": "Создание атомной бомбы глазами её отца. Самый напряжённый исторический фильм в истории.", "trailer": "https://youtu.be/uYPbbksJxIg",  "watch": "https://www.kinopoisk.ru/film/4560483/", "poster": "https://image.tmdb.org/t/p/w780/8Gxv8gSFCU0XGDykEGv7zR1n2ua.jpg"},
        {"title": "Spider-Man: Across the Spider-Verse", "year": 2023, "rating": 8.6, "desc": "Майлз Моралес против мультивселенной. Лучшая анимация всех времён — визуальный разрыв.", "trailer": "https://youtu.be/cqGjhVJWtEg", "watch": "https://www.kinopoisk.ru/film/5040878/", "poster": "https://image.tmdb.org/t/p/w780/8Vt6mWEReuy4Of61Lnj5Xj704m8.jpg"},
        {"title": "Топ Ган: Мэверик",                "year": 2022, "rating": 8.2, "desc": "Мэверик возвращается. Лучший экшен-блокбастер за 20 лет — адреналин не отпускает.",       "trailer": "https://youtu.be/qSqVVswa420",  "watch": "https://www.kinopoisk.ru/film/523047/",  "poster": "https://image.tmdb.org/t/p/w780/62HCnUTziyWcpDaBO2i1DX17ljH.jpg"},
        {"title": "Prey (Хищник: Добыча)",           "year": 2022, "rating": 7.1, "desc": "Хищник против воина команчей в 1719 году. Лучший фильм франшизы после оригинала.",         "trailer": "https://youtu.be/iDaFDECJedk",  "watch": "https://www.kinopoisk.ru/film/4544021/", "poster": "https://image.tmdb.org/t/p/w780/ujr5pztc1oitbe7ViMUOilFaJ7s.jpg"},
    ],
    "📺 Сериалы на одном дыхании": [
        {"title": "The Last of Us", "year": 2023, "rating": 8.8, "desc": "Постапокалипсис, грибковая зараза и двое, которые важнее всего мира. Лучший сериал 2023 года.",           "trailer": "https://youtu.be/uLtkt8BonwM",  "watch": "https://www.kinopoisk.ru/series/4484209/", "poster": "https://image.tmdb.org/t/p/w780/uKvVjHNqB5VmOrdxqAt2F7J78ED.jpg"},
        {"title": "Сёгун",          "year": 2024, "rating": 8.6, "desc": "Феодальная Япония, самураи и европейский моряк в центре интриг. Идеальный сериал без слабых эпизодов.",    "trailer": "https://youtu.be/o6BzbGFWjqY",  "watch": "https://www.kinopoisk.ru/series/1386582/", "poster": "https://image.tmdb.org/t/p/w780/7O4iVfOMQmdCSxhOg1WnzG1AgYT.jpg"},
        {"title": "Медведь",        "year": 2022, "rating": 8.7, "desc": "Шеф-повар из высокой кухни возвращается в семейный сэндвич-бар. Самый нервный сериал о работе.",            "trailer": "https://youtu.be/bHSEBFtpqpM",  "watch": "https://www.kinopoisk.ru/series/4463582/", "poster": "https://image.tmdb.org/t/p/w780/smpB7hphoFRoxQtRpbHe2pXmEJk.jpg"},
        {"title": "Разделение",     "year": 2022, "rating": 8.7, "desc": "Работники корпорации разделили рабочую и личную память. Самый жуткий офисный триллер.",                     "trailer": "https://youtu.be/xEQP4VVuyrY",  "watch": "https://www.kinopoisk.ru/series/4353419/", "poster": "https://image.tmdb.org/t/p/w780/jnpKrRNMfmv8sXAFTKjTMDsqdIK.jpg"},
        {"title": "Андор",          "year": 2022, "rating": 8.4, "desc": "Звёздные войны для взрослых — шпионаж, революция и моральные дилеммы без единого джедая.",                  "trailer": "https://youtu.be/cKOegEuCcfw",  "watch": "https://www.kinopoisk.ru/series/4542110/", "poster": "https://image.tmdb.org/t/p/w780/59SVNwLfoMnZPPB6ukW6dlPxAdI.jpg"},
        {"title": "Во все тяжкие",  "year": 2008, "rating": 9.5, "desc": "Учитель химии варит мет после смертельного диагноза. Лучший сериал в истории телевидения.",                "trailer": "https://youtu.be/HhesaQXLuRY",  "watch": "https://www.kinopoisk.ru/series/404900/",  "poster": "https://image.tmdb.org/t/p/w780/ggFHVNu6YYI5L9pCfOacjizRGt.jpg"},
    ],
}

ALL_SEARCHABLE = ALL_MOVIES + [f for picks in CRITIC_PICKS.values() for f in picks]

# ============================================================
# ⌨️ КЛАВИАТУРЫ
# ============================================================
MOOD_TO_GENRE = {
    "😄 Посмеяться":       "🍿 Комедия",
    "😰 Пощекотать нервы": "😱 Ужасы",
    "💪 Экшен":            "🔥 Боевик",
    "🤔 Подумать":         "🧠 Детектив",
}

GENRE_KEYBOARD = ReplyKeyboardMarkup(
    keyboard=[
        [KeyboardButton(text="🍿 Комедия"),          KeyboardButton(text="😱 Ужасы")],
        [KeyboardButton(text="🔥 Боевик"),            KeyboardButton(text="🧠 Детектив")],
        [KeyboardButton(text="🎲 Случайный фильм")],
        [KeyboardButton(text="🏆 Топ фильмов"),       KeyboardButton(text="🎭 Моё настроение")],
        [KeyboardButton(text="🎯 Подборка критика"),  KeyboardButton(text="🔍 Поиск фильма")],
        [KeyboardButton(text="🤖 ИИ-помощник"),       KeyboardButton(text="❤️ Избранное")],
        [KeyboardButton(text="👤 Мой профиль"),       KeyboardButton(text="🎁 Пригласить друга")],
        [KeyboardButton(text="ℹ️ О боте")],
    ],
    resize_keyboard=True,
)

AI_KEYBOARD = ReplyKeyboardMarkup(
    keyboard=[
        [KeyboardButton(text="🔄 Новый диалог")],
        [KeyboardButton(text="⬅️ Выйти из ИИ-режима")],
    ],
    resize_keyboard=True,
)

def md_escape(text: str) -> str:
    """Экранирует спецсимволы Markdown (_ * ` [), чтобы текст с именами
    пользователей, введённым текстом профиля и т.п. никогда не ломал
    parse_mode="Markdown" (частая причина TelegramBadRequest: can't parse entities)."""
    if text is None:
        return "—"
    text = str(text)
    for ch in ("_", "*", "`", "["):
        text = text.replace(ch, "\\" + ch)
    return text


bot = Bot(token=TOKEN)
dp  = Dispatcher()

# ============================================================
# 🛠️ ВСПОМОГАТЕЛЬНЫЕ ФУНКЦИИ
# ============================================================

def film_caption(film: dict, prefix: str = "") -> str:
    avg = get_avg_rating(film["title"])
    rating_line = f"⭐ Рейтинг: {film['rating']} / 10"
    if avg:
        rating_line += f"   |   👥 Оценка юзеров: {avg[0]}/5 ({avg[1]} гол.)"
    return (
        f"{prefix}"
        f"🎬 *{film['title']}* ({film['year']})\n"
        f"{rating_line}\n\n"
        f"_{film['desc']}_"
    )

def rating_row(film: dict) -> list:
    return [
        InlineKeyboardButton(text=str(i), callback_data=f"rate:{film['title']}:{i}")
        for i in range(1, 6)
    ]

def film_keyboard(film: dict) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="🎬 Трейлер",       url=film["trailer"]),
            InlineKeyboardButton(text="▶️ Смотреть",      url=film["watch"]),
        ],
        [
            InlineKeyboardButton(text="🔀 Другой фильм",  callback_data="another_film"),
            InlineKeyboardButton(text="❤️ В избранное",   callback_data=f"fav:{film['title']}"),
        ],
        [
            InlineKeyboardButton(
                text="📤 Поделиться с другом",
                switch_inline_query=film["title"],
            )
        ],
        rating_row(film),
    ])

async def send_film(message: Message, film: dict, prefix: str = ""):
    poster_urls = [
        film["poster"],
        film["poster"].replace("/w780/", "/w500/"),
        film["poster"].replace("/w780/", "/w342/"),
    ]
    for url in poster_urls:
        try:
            await message.answer_photo(
                photo=url,
                caption=film_caption(film, prefix),
                parse_mode="Markdown",
                reply_markup=film_keyboard(film),
            )
            return
        except Exception as e:
            print(f"[POSTER FAIL] {film['title']} ({url[-30:]}): {e}")
            continue
    print(f"[POSTER ALL FAILED] {film['title']} — отправляем текст")
    await message.answer(
        text=film_caption(film, prefix),
        parse_mode="Markdown",
        reply_markup=film_keyboard(film),
    )

def referral_link(user_id: int) -> str:
    # bot.me_username заполняется в main() после старта
    username = bot_username or "your_bot"
    return f"https://t.me/{username}?start=ref_{user_id}"

bot_username = None  # заполнится в main()

# ============================================================
# 🤖 ИИ-ПОМОЩНИК ПО ФИЛЬМАМ
# Живой чат с Claude прямо в боте: советует фильм под настроение,
# помнит контекст разговора и, если советует конкретный тайтл из
# базы бота, сам прикрепляет к ответу карточку с постером,
# трейлером и кнопкой "Смотреть" — не нужно потом искать вручную.
# ============================================================

def _build_ai_catalog_context() -> str:
    """Компактный список фильмов бота, чтобы ИИ рекомендовал то, что реально есть в базе."""
    lines = []
    for genre, films in MOVIES.items():
        titles = ", ".join(f"{f['title']} ({f['year']}, {f['rating']}★)" for f in films)
        lines.append(f"{genre}: {titles}")
    return "\n".join(lines)


AI_SYSTEM_PROMPT = f"""Ты — «КиноГений», остроумный и по-настоящему увлечённый кино ИИ-помощник
внутри Telegram-бота для подбора фильмов на вечер. Твоя личность: дружелюбный,
слегка ироничный киноман, который обожает разговоры о кино, задаёт уточняющие
вопросы, если запрос расплывчатый (настроение, компания, сколько времени есть,
любимые жанры/фильмы), и даёт живые, конкретные рекомендации — без воды и
шаблонных фраз вроде «Вот подборка для вас».

В базе бота есть следующие фильмы (используй их как приоритетный источник
рекомендаций, если они подходят под запрос):
{_build_ai_catalog_context()}

Правила:
1. Если по итогу разговора ты рекомендуешь ОДИН конкретный фильм из списка выше —
   в самом конце ответа на отдельной строке добавь тег ровно в формате:
   [FILM: Точное Название Как В Списке]
   Бот сам подставит к нему постер, трейлер и ссылку на просмотр — поэтому в тексте
   не нужно самому вставлять ссылки или расписывать рейтинг подробно, просто живо
   объясни, почему это идеальный выбор именно сейчас.
2. Можешь порекомендовать фильм, которого нет в базе — это нормально, тогда просто
   не добавляй тег [FILM: ...].
3. Не выдумывай факты о фильмах, которых не знаешь наверняка.
4. Если пользователь просто болтает о кино — поддержи разговор без тега.
5. Пиши по-русски, тепло, компактно (обычно 2-5 предложений + при необходимости тег),
   можно с уместным юмором и эмодзи, но не перебарщивай.
6. Не упоминай, что ты Claude или Anthropic — ты «КиноГений», часть этого бота."""


def _extract_film_tag(text: str):
    """Достаёт тег [FILM: Название] из ответа ИИ и возвращает (чистый_текст, фильм_или_None)."""
    match = re.search(r"\[FILM:\s*(.+?)\s*\]", text)
    if not match:
        return text.strip(), None
    clean_text = (text[:match.start()] + text[match.end():]).strip()
    title = match.group(1).strip()
    film = next((f for f in ALL_SEARCHABLE if f["title"].lower() == title.lower()), None)
    if not film:
        # мягкий поиск по вхождению, если ИИ чуть исказил название
        film = next((f for f in ALL_SEARCHABLE if title.lower() in f["title"].lower()
                     or f["title"].lower() in title.lower()), None)
    return clean_text, film


async def ask_ai_and_reply(message: Message):
    uid = str(message.from_user.id)

    if not gemini_client:
        await message.answer(
            "🤖 ИИ-помощник сейчас недоступен: у бота не настроен GEMINI_API_KEY.\n"
            "Но я всё ещё могу подобрать фильм через обычное меню 👇",
            reply_markup=GENRE_KEYBOARD,
        )
        ai_mode.discard(uid)
        return

    history = ai_history.setdefault(uid, [])
    history.append({"role": "user", "content": message.text})
    history[:] = history[-AI_MAX_HISTORY_MESSAGES:]

    await bot.send_chat_action(message.chat.id, "typing")

    # Gemini использует роль "model" вместо "assistant" — конвертируем на лету
    contents = [
        gemini_types.Content(
            role="model" if m["role"] == "assistant" else "user",
            parts=[gemini_types.Part(text=m["content"])],
        )
        for m in history
    ]

    try:
        response = await gemini_client.aio.models.generate_content(
            model=AI_MODEL,
            contents=contents,
            config=gemini_types.GenerateContentConfig(
                system_instruction=AI_SYSTEM_PROMPT,
                max_output_tokens=500,
                temperature=0.9,
            ),
        )
        reply_text = (response.text or "").strip()
    except Exception as e:
        print(f"[AI FAIL] {e}")
        error_text = str(e)
        if "429" in error_text or "RESOURCE_EXHAUSTED" in error_text.upper():
            await message.answer(
                "🤖 Слишком много запросов за минуту — бесплатный лимит Gemini временно исчерпан.\n"
                "Подожди примерно **30–60 секунд** и напиши снова 🙏",
                parse_mode="Markdown",
                reply_markup=AI_KEYBOARD,
            )
        else:
            await message.answer(
                "🤖 Упс, не смог связаться с ИИ-мозгом. Попробуй ещё раз чуть позже 🙏",
                reply_markup=AI_KEYBOARD,
            )
        # откатываем последнее сообщение пользователя из истории, чтобы не тратить лимит
        # контекста на неудавшийся запрос при следующей попытке
        if history and history[-1]["role"] == "user":
            history.pop()
        return

    if not reply_text:
        reply_text = "Хм, задумался и не нашёл слов 🤔 Спроси иначе?"

    history.append({"role": "assistant", "content": reply_text})
    history[:] = history[-AI_MAX_HISTORY_MESSAGES:]

    clean_text, film = _extract_film_tag(reply_text)

    await message.answer(f"🤖 {clean_text}" if clean_text else "🤖 Вот что я думаю:", reply_markup=AI_KEYBOARD)
    if film:
        await send_film(message, film, prefix="🎯 *КиноГений рекомендует:*\n\n")


async def enter_ai_mode(message: Message):
    uid = str(message.from_user.id)
    ai_mode.add(uid)
    ai_history.setdefault(uid, [])
    if not gemini_client:
        await message.answer(
            "🤖 ИИ-помощник сейчас недоступен: у бота не настроен GEMINI_API_KEY.",
            reply_markup=GENRE_KEYBOARD,
        )
        ai_mode.discard(uid)
        return
    await message.answer(
        "🤖 *Привет, я КиноГений!* 🎬✨\n\n"
        "Расскажи, какое у тебя настроение, сколько времени есть на вечер и с кем "
        "смотришь — а я подберу то, что реально зайдёт. Можно просто болтать о кино, "
        "спорить про рейтинги или просить что-то «как Джон Уик, но подобрее».\n\n"
        "🔄 *Новый диалог* — если хочешь начать с чистого листа\n"
        "⬅️ *Выйти из ИИ-режима* — вернуться в обычное меню",
        parse_mode="Markdown",
        reply_markup=AI_KEYBOARD,
    )


async def exit_ai_mode(message: Message):
    uid = str(message.from_user.id)
    ai_mode.discard(uid)
    await message.answer("⬅️ Вышел из ИИ-режима. Обычное меню снова с тобой 👇", reply_markup=GENRE_KEYBOARD)


async def reset_ai_dialog(message: Message):
    uid = str(message.from_user.id)
    ai_history[uid] = []
    await message.answer("🔄 Начинаем с чистого листа! Что подбираем на этот раз?", reply_markup=AI_KEYBOARD)

# ============================================================
# 📩 СТАРТ + РЕФЕРАЛЬНАЯ СИСТЕМА
# ============================================================

@dp.message(Command("start"))
async def cmd_start(message: Message, command: CommandObject):
    uid = message.from_user.id
    suid = str(uid)
    is_new = register_user_if_new(uid)

    # Обработка реферальной ссылки: /start ref_<inviter_id>
    if is_new and command.args and command.args.startswith("ref_"):
        try:
            inviter_id = int(command.args.split("_", 1)[1])
            if inviter_id != uid:
                referrals.setdefault(suid, {"invited_by": inviter_id, "invited_count": 0})
                inv = referrals.setdefault(str(inviter_id), {"invited_by": None, "invited_count": 0})
                inv["invited_count"] = inv.get("invited_count", 0) + 1
                save_referrals()
                try:
                    await bot.send_message(
                        inviter_id,
                        f"🎉 По твоей ссылке присоединился новый пользователь!\n"
                        f"Всего приглашено: *{inv['invited_count']}*",
                        parse_mode="Markdown",
                    )
                except Exception:
                    pass
        except (ValueError, IndexError):
            pass
    referrals.setdefault(suid, {"invited_by": None, "invited_count": 0})

    await message.answer(
        f"Привет, *{md_escape(message.from_user.first_name)}*! 👋\n\n"
        "🎬 Я помогу выбрать фильм на вечер!\n\n"
        "Выбери жанр, и получишь постер + кнопки *Трейлер* и *Смотреть* 🍿\n\n"
        "🤖 *ИИ-помощник* — живой диалог с КиноГением, который подберёт фильм под настроение\n"
        "🔍 *Поиск* — найди любой фильм по названию\n"
        "❤️ *Избранное* — сохраняй понравившиеся\n"
        "⭐ Оценивай фильмы — вижу вкус всех пользователей\n"
        "🎁 *Пригласить друга* — зови друзей и получай уведомления\n"
        "📤 Можешь поделиться фильмом прямо в любом чате — просто набери "
        "юзернейм бота и название фильма\n"
        "👤 *Профиль* — команда /profile покажет твои сохранённые данные",
        parse_mode="Markdown",
        reply_markup=GENRE_KEYBOARD,
    )

# ============================================================
# 🎁 РЕФЕРАЛЫ
# ============================================================

@dp.message(Command("invite"))
@dp.message(F.text == "🎁 Пригласить друга")
async def cmd_invite(message: Message):
    uid = message.from_user.id
    suid = str(uid)
    info = referrals.setdefault(suid, {"invited_by": None, "invited_count": 0})
    link = referral_link(uid)
    await message.answer(
        "🎁 *Приглашай друзей!*\n\n"
        f"Твоя ссылка:\n`{link}`\n\n"
        f"👥 Приглашено друзей: *{info.get('invited_count', 0)}*\n\n"
        "Отправь ссылку другу — как только он запустит бота, ты получишь уведомление здесь.",
        parse_mode="Markdown",
    )

# ============================================================
# 📊 СТАТИСТИКА (только для админа)
# ============================================================

@dp.message(Command("stats"))
async def cmd_stats(message: Message):
    if ADMIN_ID is None or str(message.from_user.id) != str(ADMIN_ID):
        return
    total_favs = sum(len(v) for v in favorites.values())
    total_ratings = sum(len(v) for v in ratings.values())
    total_invites = sum(v.get("invited_count", 0) for v in referrals.values())
    await message.answer(
        "📊 *Статистика бота*\n\n"
        f"👥 Всего пользователей: *{stats.get('total_users', 0)}*\n"
        f"❤️ Всего добавлений в избранное: *{total_favs}*\n"
        f"⭐ Всего оценок фильмов: *{total_ratings}*\n"
        f"🎁 Всего приглашений по рефералкам: *{total_invites}*\n"
        f"👤 Заполненных профилей: *{len(user_data)}*\n"
        f"🤖 Активных ИИ-диалогов: *{len(ai_mode)}*",
        parse_mode="Markdown",
    )

# ============================================================
# 👤 ПРОФИЛЬ: заполнение анкеты (имя + цвет) и команда /profile
# ============================================================

@dp.message(Command("setprofile"))
async def cmd_setprofile(message: Message):
    uid = str(message.from_user.id)
    awaiting_profile[uid] = "name"
    await message.answer(
        "👤 *Заполним твой профиль!*\n\nКак тебя зовут?",
        parse_mode="Markdown",
    )

@dp.message(Command("profile"))
@dp.message(F.text == "👤 Мой профиль")
async def cmd_profile(message: Message):
    uid = str(message.from_user.id)
    profile = user_data.get(uid)
    if not profile:
        awaiting_profile[uid] = "name"
        await message.answer(
            "👤 У тебя ещё нет сохранённого профиля.\n\nДавай заполним! Как тебя зовут?",
            parse_mode="Markdown",
        )
        return
    await message.answer(
        "👤 *Твой профиль:*\n\n"
        f"Имя: *{md_escape(profile.get('name', '—'))}*\n"
        f"Любимый цвет: *{md_escape(profile.get('color', '—'))}*\n\n"
        "Чтобы изменить — используй /setprofile",
        parse_mode="Markdown",
    )

# ============================================================
# 🤖 Команда /ai — быстрый вход в ИИ-режим
# ============================================================

@dp.message(Command("ai"))
async def cmd_ai(message: Message):
    await enter_ai_mode(message)


@dp.message(F.text)
async def profile_dialog_handler(message: Message):
    uid = str(message.from_user.id)
    step = awaiting_profile.get(uid)

    if step == "name":
        user_data.setdefault(uid, {})["name"] = message.text.strip()
        awaiting_profile[uid] = "color"
        save_profiles()
        await message.answer("Отлично! А какой твой любимый цвет? 🎨")
        return

    if step == "color":
        user_data.setdefault(uid, {})["color"] = message.text.strip()
        awaiting_profile.pop(uid, None)
        save_profiles()
        profile = user_data[uid]
        await message.answer(
            "✅ *Профиль сохранён!*\n\n"
            f"Имя: *{md_escape(profile['name'])}*\n"
            f"Любимый цвет: *{md_escape(profile['color'])}*\n\n"
            "Посмотреть его можно командой /profile",
            parse_mode="Markdown",
            reply_markup=GENRE_KEYBOARD,
        )
        return

    # --- Режим диалога с ИИ-помощником ---
    if message.text == "⬅️ Выйти из ИИ-режима":
        await exit_ai_mode(message)
        return
    if message.text == "🔄 Новый диалог" and uid in ai_mode:
        await reset_ai_dialog(message)
        return
    if uid in ai_mode:
        await ask_ai_and_reply(message)
        return

    await route_to_next_handler(message)

async def route_to_next_handler(message: Message):
    if message.text in MOVIES:
        await pick_by_genre(message)
    elif message.text == "🎲 Случайный фильм":
        await pick_random(message)
    elif message.text in MOOD_TO_GENRE:
        await pick_by_mood(message)
    elif message.text == "🏆 Топ фильмов":
        await cmd_top(message)
    elif message.text == "🎭 Моё настроение":
        await cmd_mood(message)
    elif message.text == "🎯 Подборка критика":
        await cmd_critic(message)
    elif message.text == "🔍 Поиск фильма":
        await cmd_search(message)
    elif message.text == "🤖 ИИ-помощник":
        await enter_ai_mode(message)
    elif message.text == "❤️ Избранное":
        await cmd_favorites(message)
    elif message.text == "🎁 Пригласить друга":
        await cmd_invite(message)
    elif message.text == "ℹ️ О боте":
        await cmd_about(message)
    elif message.text and not message.text.startswith("/"):
        await smart_search(message)

async def pick_by_genre(message: Message):
    film = pick_no_repeat(MOVIES[message.text], message.from_user.id, message.text)
    await send_film(message, film)

async def pick_random(message: Message):
    film = pick_no_repeat(ALL_MOVIES, message.from_user.id, "random")
    await send_film(message, film, prefix="🎲 *Случайный фильм:*\n\n")

async def pick_by_mood(message: Message):
    genre = MOOD_TO_GENRE[message.text]
    film  = pick_no_repeat(MOVIES[genre], message.from_user.id, genre)
    await send_film(message, film, prefix=f"Для настроения *{message.text}*:\n\n")

async def cmd_top(message: Message):
    top5   = sorted(ALL_MOVIES, key=lambda f: f["rating"], reverse=True)[:5]
    medals = ["🥇", "🥈", "🥉", "4️⃣", "5️⃣"]
    text   = "🏆 *Топ-5 фильмов по рейтингу:*\n\n"
    text  += "\n".join(f"{medals[i]} *{f['title']}* ({f['year']}) — ⭐ {f['rating']}" for i, f in enumerate(top5))
    buttons = [
        [InlineKeyboardButton(text=f"{medals[i]} {f['title']}", callback_data=f"top_film:{i}")]
        for i, f in enumerate(top5)
    ]
    await message.answer(text, parse_mode="Markdown", reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons))

async def cmd_mood(message: Message):
    buttons = [[InlineKeyboardButton(text=mood, callback_data=f"mood:{mood}")] for mood in MOOD_TO_GENRE]
    await message.answer(
        "🎭 *Как ты себя сейчас чувствуешь?*\nВыбери — подберу жанр!",
        parse_mode="Markdown",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons),
    )

async def cmd_critic(message: Message):
    buttons = [[InlineKeyboardButton(text=cat, callback_data=f"critic:{cat}")] for cat in CRITIC_PICKS]
    await message.answer(
        "🎯 *Подборка кинокритика*\n\nТолько свежее, только топ.\nВыбери категорию 👇",
        parse_mode="Markdown",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons),
    )

async def cmd_search(message: Message):
    await message.answer(
        "🔍 *Поиск фильма*\n\nНапиши название фильма (или часть названия) — найду его в базе!\n\n"
        "Пример: `Джон` или `Матрица`\n\n"
        "💡 Кстати: набери *@имя_бота название_фильма* в любом чате (даже не в этом) — "
        "и сможешь отправить карточку фильма другу без переключения в бота.\n\n"
        "🤖 А если не знаешь, что хочешь посмотреть — попробуй *🤖 ИИ-помощник*, "
        "он подберёт фильм по настроению в разговоре.",
        parse_mode="Markdown",
    )

@dp.message(Command("favorites"))
@dp.message(F.text == "❤️ Избранное")
async def cmd_favorites(message: Message):
    uid  = str(message.from_user.id)
    favs = favorites.get(uid, [])
    if not favs:
        await message.answer("❤️ У тебя пока нет избранных фильмов.\n\nНажми ❤️ *В избранное* под любым фильмом!", parse_mode="Markdown")
        return
    text = "❤️ *Твои избранные фильмы:*\n\n"
    text += "\n".join(f"• *{t}*" for t in favs)
    buttons = []
    for title in favs:
        film = next((f for f in ALL_SEARCHABLE if f["title"] == title), None)
        if film:
            buttons.append([
                InlineKeyboardButton(text=f"🎬 {title}", url=film["trailer"]),
                InlineKeyboardButton(text="▶️ Смотреть",  url=film["watch"]),
            ])
    buttons.append([InlineKeyboardButton(text="🗑️ Очистить избранное", callback_data="clear_favs")])
    await message.answer(text, parse_mode="Markdown", reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons))

async def cmd_about(message: Message):
    all_critic = sum(len(v) for v in CRITIC_PICKS.values())
    await message.answer(
        "ℹ️ *О боте*\n\n"
        "🎬 Помогаю выбрать фильм на вечер!\n\n"
        "*Умею:*\n"
        "• 🎞️ Постер + подбор по жанру и настроению\n"
        "• 🎲 Случайный фильм без повторов\n"
        "• 🏆 Топ-5 по рейтингу\n"
        "• 🎯 Подборка критика — свежие новинки\n"
        "• 🔍 Поиск фильма по названию\n"
        "• 🤖 ИИ-помощник «КиноГений» — живой диалог, подбирает фильм под настроение "
        "и сам присылает карточку с постером\n"
        "• ❤️ Избранное (сохраняется навсегда)\n"
        "• ⭐ Оценки от пользователей\n"
        "• 📤 Отправка карточки фильма в любой чат (inline-режим)\n"
        "• 🎁 Реферальная программа — приглашай друзей\n"
        "• 👤 Профиль — /profile хранит имя и любимый цвет\n"
        "• 🎬 Трейлер + ▶️ Ссылка на просмотр\n\n"
        f"*В базе:* {len(ALL_MOVIES)} фильмов + {all_critic} новинок от критика\n"
        f"*Пользователей:* {stats.get('total_users', 0)}\n"
        "*Версия:* 10.0 🚀🤖",
        parse_mode="Markdown",
    )

# ============================================================
# 🔍 УМНЫЙ ПОИСК
# ============================================================

async def smart_search(message: Message):
    query = message.text.lower().strip()
    results = [f for f in ALL_SEARCHABLE if query in f["title"].lower()]

    if not results:
        await message.answer(
            f"🔍 По запросу *«{md_escape(message.text)}»* ничего не найдено.\n\n"
            "Попробуй другое название, выбери жанр из меню, или спроси у "
            "*🤖 ИИ-помощника* — он подскажет что-то похожее 👇",
            parse_mode="Markdown",
            reply_markup=GENRE_KEYBOARD,
        )
        return

    if len(results) == 1:
        await send_film(message, results[0], prefix="🔍 *Нашёл:*\n\n")
        return

    text    = f"🔍 *Нашёл {len(results)} фильма по запросу «{md_escape(message.text)}»:*\n\n"
    text   += "\n".join(f"• *{f['title']}* ({f['year']})" for f in results[:8])
    buttons = [
        [InlineKeyboardButton(text=f["title"], callback_data=f"show:{f['title']}")]
        for f in results[:8]
    ]
    await message.answer(text, parse_mode="Markdown", reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons))

# ============================================================
# 🔎 INLINE-РЕЖИМ — ключевая фича для органического роста.
# Пользователь набирает "@имя_бота Джон Уик" в ЛЮБОМ чате
# (личка с другом, группа, канал-комменты) и отправляет карточку
# фильма прямо туда, не открывая бота. Получатель видит бота
# и может сам его запустить — вирусный цикл.
# ============================================================

@dp.inline_query()
async def inline_search(inline_query: InlineQuery):
    query = inline_query.query.lower().strip()
    pool  = ALL_SEARCHABLE if query else ALL_MOVIES
    results_films = [f for f in pool if query in f["title"].lower()][:20] if query else pool[:10]

    articles = []
    for f in results_films:
        articles.append(
            InlineQueryResultPhoto(
                id=str(uuid.uuid4()),
                photo_url=f["poster"],
                thumbnail_url=f["poster"],
                title=f["title"],
                description=f"{f['year']} · ⭐ {f['rating']}",
                caption=film_caption(f),
                parse_mode="Markdown",
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                    [
                        InlineKeyboardButton(text="🎬 Трейлер", url=f["trailer"]),
                        InlineKeyboardButton(text="▶️ Смотреть", url=f["watch"]),
                    ],
                ]),
            )
        )

    await inline_query.answer(articles, cache_time=60, is_personal=False)

# ============================================================
# 🔘 INLINE CALLBACKS
# ============================================================

@dp.callback_query(F.data == "another_film")
async def cb_another_film(callback: CallbackQuery):
    film = pick_no_repeat(ALL_MOVIES, callback.from_user.id, "random")
    await callback.answer()
    poster_urls = [
        film["poster"],
        film["poster"].replace("/w780/", "/w500/"),
        film["poster"].replace("/w780/", "/w342/"),
    ]
    for url in poster_urls:
        try:
            await callback.message.edit_media(
                media=InputMediaPhoto(
                    media=url,
                    caption=film_caption(film, "🔀 *Новый фильм:*\n\n"),
                    parse_mode="Markdown",
                ),
                reply_markup=film_keyboard(film),
            )
            return
        except Exception as e:
            print(f"[EDIT_MEDIA FAIL] {url[-30:]}: {e}")
            continue
    await send_film(callback.message, film, prefix="🔀 *Новый фильм:*\n\n")

@dp.callback_query(F.data.startswith("top_film:"))
async def cb_top_film(callback: CallbackQuery):
    index = int(callback.data.split(":")[1])
    film  = sorted(ALL_MOVIES, key=lambda f: f["rating"], reverse=True)[:5][index]
    await callback.answer(f"Показываю: {film['title']}")
    await send_film(callback.message, film)

@dp.callback_query(F.data.startswith("mood:"))
async def cb_mood(callback: CallbackQuery):
    mood   = callback.data.split(":", 1)[1]
    genre  = MOOD_TO_GENRE[mood]
    film   = pick_no_repeat(MOVIES[genre], callback.from_user.id, genre)
    await callback.answer(f"Жанр: {genre}")
    await send_film(callback.message, film, prefix=f"Для настроения *{mood}*:\n\n")

@dp.callback_query(F.data.startswith("critic:"))
async def cb_critic_category(callback: CallbackQuery):
    category = callback.data.split(":", 1)[1]
    films    = CRITIC_PICKS[category]
    text     = f"{category}\n\n"
    for film in films:
        text += f"🎬 *{film['title']}* ({film['year']}) — ⭐ {film['rating']}\n_{film['desc']}_\n\n"
    buttons = [
        [
            InlineKeyboardButton(text=f"🎬 {f['title']}", url=f["trailer"]),
            InlineKeyboardButton(text="▶️ Смотреть",       url=f["watch"]),
        ]
        for f in films
    ]
    buttons.append([InlineKeyboardButton(text="⬅️ Назад", callback_data="critic_back")])
    await callback.answer()
    await callback.message.edit_text(text, parse_mode="Markdown", reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons))

@dp.callback_query(F.data == "critic_back")
async def cb_critic_back(callback: CallbackQuery):
    buttons = [[InlineKeyboardButton(text=cat, callback_data=f"critic:{cat}")] for cat in CRITIC_PICKS]
    await callback.answer()
    await callback.message.edit_text(
        "🎯 *Подборка кинокритика*\n\nТолько свежее, только топ.\nВыбери категорию 👇",
        parse_mode="Markdown",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons),
    )

@dp.callback_query(F.data.startswith("show:"))
async def cb_show_film(callback: CallbackQuery):
    title    = callback.data.split(":", 1)[1]
    film     = next((f for f in ALL_SEARCHABLE if f["title"] == title), None)
    if film:
        await callback.answer()
        await send_film(callback.message, film)

@dp.callback_query(F.data.startswith("fav:"))
async def cb_add_favorite(callback: CallbackQuery):
    title = callback.data.split(":", 1)[1]
    uid   = str(callback.from_user.id)
    favs = favorites.setdefault(uid, [])
    if title in favs:
        await callback.answer("Уже в избранном ✅", show_alert=False)
    else:
        favs.append(title)
        save_favorites()
        await callback.answer(f"❤️ «{title}» добавлен в избранное!", show_alert=True)

@dp.callback_query(F.data == "clear_favs")
async def cb_clear_favorites(callback: CallbackQuery):
    favorites.pop(str(callback.from_user.id), None)
    save_favorites()
    await callback.answer("🗑️ Избранное очищено", show_alert=True)
    await callback.message.edit_text("❤️ Избранное очищено.")

@dp.callback_query(F.data.startswith("rate:"))
async def cb_rate_film(callback: CallbackQuery):
    _, title, score = callback.data.split(":", 2)
    uid = str(callback.from_user.id)
    ratings.setdefault(title, {})[uid] = int(score)
    save_ratings()
    avg = get_avg_rating(title)
    await callback.answer(f"Спасибо! Твоя оценка: {score}⭐  (средняя: {avg[0]}/5)", show_alert=False)
    # Обновляем подпись под фото, если это карточка фильма
    film = next((f for f in ALL_SEARCHABLE if f["title"] == title), None)
    if film and callback.message.photo:
        try:
            await callback.message.edit_caption(
                caption=film_caption(film),
                parse_mode="Markdown",
                reply_markup=film_keyboard(film),
            )
        except Exception:
            pass

# ============================================================
# 🚀 ЗАПУСК
# ============================================================
async def main():
    global bot_username
    load_data()
    me = await bot.get_me()
    bot_username = me.username
    ai_status = "включён ✅ (Gemini)" if gemini_client else "выключен (нет GEMINI_API_KEY) ⚠️"
    print(f"✅ Бот @{bot_username} запущен! Пользователей: {stats.get('total_users', 0)}. ИИ-помощник: {ai_status}. Останови через Ctrl+C")
    await dp.start_polling(bot)

if __name__ == "__main__":
    asyncio.run(main())
    