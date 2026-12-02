"""Hazır (kodda saxlanan) məktub şablonları — "AI ilə məktub yaz"-da hər kəsə görünür, ilk seçimdir.

İstifadəçinin öz şablonlarından (LetterTemplate, "Şablonlarım") fərqi: mətn olduğu kimi qalır — AI-ya getmir,
yalnız müraciət sətri ("Hörmətli Rauf bəy,") kontaktın adından qurulur və imza şablonun öz imzasıdır
(göndərən əməkdaşın adı ilə adi imza yox). Azərbaycan dilindən başqa dil seçiləndə və "Yenidən yarat"-da
şablon AI-ya şablon kimi verilir (app/outreach/mail.py), imza yenə bu şablonunku olur.

Formda dəyəri "builtin:<açar>" kimidir (istifadəçi şablonları — rəqəmli id).
"""
from __future__ import annotations

import functools
import os
import re
from dataclasses import dataclass

PREFIX = "builtin:"


@dataclass(frozen=True)
class Builtin:
    key: str
    name: str          # formdakı ad
    subject: str
    body: str          # {salutation} — müraciət sətri
    signature: str     # "Hörmətlə," + şirkətin əlaqə bloku

    @property
    def ref(self) -> str:
        return PREFIX + self.key


_SEAPORT_SUBJECT = "“Seaport Catering” — korporativ qidalanma və keyterinq xidmətləri"
_SEAPORT_TEXT = (
    "İctimai iaşə sahəsində ixtisaslaşmış şirkət olaraq müxtəlif sektorlarda fəaliyyət göstərən müəssisələrə "
    "beynəlxalq standartlara uyğun korporativ qidalanma və peşəkar keyterinq xidmətləri təqdim edirik.\n\n"
    "Keyfiyyət, qida təhlükəsizliyi və etibarlılıq fəaliyyətimizin əsas prinsipləridir. Qidalanmanın təşkilini "
    "öz üzərimizə götürərək vaxtınıza və resurslarınıza qənaət etməyinizə, əsas fəaliyyətinizə fokuslanmağınıza "
    "imkan yaradırıq.\n\n"
    "Sizinlə əməkdaşlıq imkanlarını müzakirə etməkdən və xidmətlərimizi təqdim etməkdən məmnun olarıq."
)
_SEAPORT_SIGNATURE = (
    "Hörmətlə,\n"
    "Sales Support Team\n"
    "“Seaport Catering” MMC\n\n"
    "M: (+994) 102395025\n"
    "E: sales@seaport-catering.az;corporate@seaport-catering.az\n"
    "A: Çıraq Plaza, Bakı şəhəri, Tbilisi prospekti 49C, AZ1065.6-cı mərtəbə"
)

# Şəxsə: "Hörmətli Rauf bəy," + "Sizi “Seaport Catering” şirkəti adından salamlayırıq!"
SEAPORT_INTRO = Builtin(
    key="seaport-intro",
    name="Seaport Catering — şəxsə (Hörmətli … bəy / xanım)",
    subject=_SEAPORT_SUBJECT,
    body="{salutation}\n\nSizi “Seaport Catering” şirkəti adından salamlayırıq!\n\n" + _SEAPORT_TEXT,
    signature=_SEAPORT_SIGNATURE,
)
# Şirkətə (adsız): müraciət sətri yoxdur, şirkət adından salam
SEAPORT_COMPANY = Builtin(
    key="seaport-company",
    name="Seaport Catering — şirkət adından (şəxsin adı olmadan)",
    subject=_SEAPORT_SUBJECT,
    body="“Seaport Catering” şirkəti Sizi salamlayır!\n\n" + _SEAPORT_TEXT,
    signature=_SEAPORT_SIGNATURE,
)

BUILTINS: dict[str, Builtin] = {b.ref: b for b in (SEAPORT_INTRO, SEAPORT_COMPANY)}
DEFAULT = SEAPORT_INTRO.ref
# Şəxsə müraciətli şablon seçilib, amma alıcının adı yoxdur (şirkətin / elanın emaili) — şirkət adından olanı
WITHOUT_NAME = {SEAPORT_INTRO.ref: SEAPORT_COMPANY}


def get(ref: str | None) -> Builtin | None:
    return BUILTINS.get(ref or "")


def is_ref(value: str | None) -> bool:
    """Formdan gələn şablon dəyəri: hazır şablon və ya istifadəçi şablonunun id-si."""
    return bool(value) and (value in BUILTINS or value.isdigit())


_SURNAME = re.compile(r"(ova|yeva|eva|ov|yev|ev|zadə|zade)$")      # Əliyev, Əliyeva, Həsənzadə
_FEMALE_SURNAME = re.compile(r"(ova|yeva|eva)$")
_MALE_SURNAME = re.compile(r"(ov|yev|ev)$")
_TITLES = {"dr", "dr.", "prof", "prof.", "cənab", "xanım", "bəy", "mr", "mr.", "mrs", "mrs.", "ms", "ms."}


_FOLD = str.maketrans({"ə": "e", "ı": "i", "ö": "o", "ü": "u", "ğ": "g", "ş": "s", "ç": "c", "̇": None})

# Tez-tez rast gəlinən adlar (diakritiksiz, kiçik hərflə: "Əsgər" → "esger") — müraciət üçün cins
MALE_NAMES = frozenset("""
anar elvin rauf esger eli vuqar tural orxan resad rasad kamran elnur ilkin ramin samir ferid farid emil nicat ruslan
rufet rufat elcin elsen ilham cavid murad memmed mehemmed mammad huseyn hesen hasan eldar fuad rovsen zaur namiq
vusal seymur ceyhun tofiq sahin natiq faiq azer eldeniz rasim rafael resul rasul yusif ibrahim ismayil mirze musa
isa kenan toqrul tugrul agil akif arif babek bextiyar cemil elmar emin etibar fexri qalib hikmet ilqar intiqam kerim
mahir mubariz nadir nurlan oqtay perviz qasim ramil sabir sahib telman ulvi valeh vasif yaqub zakir ziya aqsin
ferhad farhad aydin eziz aziz elsad eltun ilyas kamil semed samed rafiq vaqif vidadi xalid yasin elxan elsever
emil fizuli habil ilqar kamal kemal mehdi mirzaga nemet novruz polad rehim rahim sadiq sefer tahir teymur turan
ulvi vahid xeyal yaver zahid elmir elmar ilgar elnur emin ayxan aykhan
""".split())
FEMALE_NAMES = frozenset("""
aysel leyla gunel nermin narmin sebine sabina fidan aynur gulnar konul sevinc nigar lale ulviyye aytac afaq aygun
aynure banu cemile dilber elmira esmer ferqane gulsen gunay humay ilahe jale kamale kemale lamiye leman mehriban
melek nergiz nezrin nazrin nurane nurlana pervane parvane rena reyhan semire samira sevda sevil sehla sona terane
tarana turane ulker vusale xedice yegane zehra zeyneb zemfira zerife aida arzu ayten aysu aybeniz elnare elvira
esmira gulay gultekin inci irade kamile lala metanet naile nuray rubabe samire sabire sebnem sefa selcan sudabe
tamilla tunzale ulduz vefa xatire zulfiyye zumrud aydan aytan gulnare nigare kubra amina emine
fatime fatma meryem mariam medine nilufer saide sahnaz sahane zarine
""".split())


def _fold(word: str) -> str:
    """"Əsgər" → "esger", "İlkin" → "ilkin" (casefold "İ"-ni "i̇" edir — üst nöqtə atılır)."""
    return word.casefold().translate(_FOLD)


def _name_rule(first: str) -> str:
    """Siyahıda olmayan ad, AI da yoxdursa: -a / -ə / -e ilə bitən adlar əsasən qadın adıdır (Leyla, Səbinə)."""
    return "xanım" if _fold(first).endswith(("a", "e")) else "bəy"


@functools.lru_cache(maxsize=512)
def _ai_gender(first: str) -> str | None:
    """Siyahıda olmayan ad üçün qısa AI sualı: kişi, yoxsa qadın adı? Açar / şəbəkə yoxdursa — None."""
    if not os.environ.get("OPENAI_API_KEY"):
        return None
    try:
        from openai import OpenAI

        from app.ai_filter import OPENAI_MAX_RETRIES
        from app.ai_scoring import DEFAULT_MODEL, chat_json

        model = os.environ.get("AI_EMAIL_MODEL") or os.environ.get("AI_MODEL_V2") or DEFAULT_MODEL
        client = OpenAI(api_key=os.environ["OPENAI_API_KEY"], max_retries=OPENAI_MAX_RETRIES, timeout=15)
        out, _ = chat_json(client, model,
                           "Is this given name (Azerbaijani, Turkish, Russian or other) usually male or female? "
                           "Answer with the most likely one.",
                           first, {"type": "object", "additionalProperties": False, "required": ["gender"],
                                   "properties": {"gender": {"type": "string", "enum": ["male", "female"]}}},
                           "gender", max_tokens=20)
        return {"male": "bəy", "female": "xanım"}.get(out.get("gender"))
    except Exception:
        return None


def guess_gender(first: str) -> str:
    """Addan "bəy" / "xanım": əvvəl adlar siyahısı, sonra AI, sonra adın sonu."""
    key = _fold(first)
    if key in MALE_NAMES:
        return "bəy"
    if key in FEMALE_NAMES:
        return "xanım"
    return _ai_gender(key) or _name_rule(first)


def _cap(word: str) -> str:
    """"esger" → "Esger", "ilkin" → "İlkin" (yalnız tam kiçik hərflə yazılmış ad düzəlir)."""
    if not word or word != word.casefold():
        return word
    head = {"i": "İ", "ı": "I"}.get(word[0], word[0].upper())
    return head + word[1:]


def salutation(name: str | None, gender: str | None = None) -> str:
    """Müraciət: "Hörmətli Rauf bəy," / "Hörmətli Aygün xanım,". Cins: `gender` (formda seçilibsə), yoxsa soyaddan
    (Əliyev / Əliyeva) və ya ata adından (oğlu / qızı), yoxsa addan (`guess_gender`) — həmişə biri seçilir.
    Soyad əvvəl də yazıla bilər ("Əliyev Rauf"). Ad yoxdursa — "Hörmətli cənab / xanım,"."""
    words = [w.strip(",.;") for w in (name or "").split()]
    words = [w for w in words if w and w.casefold() not in _TITLES]
    low = [w.casefold() for w in words]
    gender = gender if gender in ("bəy", "xanım") else None
    if gender:
        pass
    elif "qızı" in low or "qizi" in low:
        gender = "xanım"
    elif "oğlu" in low or "oglu" in low:
        gender = "bəy"
    else:
        for w in low:
            if _FEMALE_SURNAME.search(w):
                gender = "xanım"
                break
            if _MALE_SURNAME.search(w):
                gender = "bəy"
                break
    skip = set()
    for i, w in enumerate(low):
        if w in ("oğlu", "oglu", "qızı", "qizi"):
            skip.update({i, i - 1})          # "Rəşid oğlu" — ata adı, müraciətə düşmür
        elif _SURNAME.search(w) and len(words) > 1:
            skip.add(i)
    first = next((w for i, w in enumerate(words) if i not in skip), None)
    if first is None:
        return "Hörmətli cənab / xanım,"
    return f"Hörmətli {_cap(first)} {gender or guess_gender(first)},"


def for_recipient(b: Builtin, contact_name: str | None) -> Builtin:
    """Şəxsə müraciətli şablon, amma alıcının adı yoxdur → şirkət adından olan variant ("Hörmətli cənab / xanım"
    əvəzinə "“Seaport Catering” şirkəti Sizi salamlayır!")."""
    return WITHOUT_NAME.get(b.ref, b) if not (contact_name or "").strip() else b


def fill(b: Builtin, contact_name: str | None, gender: str | None = None) -> dict[str, str]:
    """{subject, body} — body imzasızdır (imza `b.signature`, mail.with_signature əlavə edir).
    `gender` — formda seçilmiş "bəy" / "xanım" (boş — avtomatik)."""
    return {"subject": b.subject, "body": b.body.replace("{salutation}", salutation(contact_name, gender))}


def template_text(b: Builtin) -> str:
    """AI üçün şablon mətni (başqa dil / "Yenidən yarat"): müraciət sətri boşluq kimi (şirkət variantında yoxdur)."""
    return b.body.replace("{salutation}", "Hörmətli [Ad] bəy / xanım,")
