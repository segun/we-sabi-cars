"""Cheap scope checks before the car-focused assistant is called."""

import re

OUT_OF_SCOPE = "I can only help with cars and finding car listings. Please ask me about a car."

_CAR_TERMS = re.compile(
    r"\b(?:cars?|vehicles?|automobiles?|autos?|suvs?|sedans?|saloon|hatchbacks?|"
    r"crossovers?|pickups?|wagons?|coupes?|convertibles?|minivans?|"
    r"4matic|4runner|highlander|land\s*cruiser|range\s*rover|"
    r"mercedes(?:\s*[- ]?\s*benz)?|benz|toyota|honda|lexus|bmw|audi|porsche|"
    r"volkswagen|volvo|hyundai|kia|nissan|infiniti|ford|chevrolet|jeep|tesla|"
    r"subaru|mazda|mitsubishi|peugeot|renault|acura|cadillac|lincoln|genesis|"
    r"suzuki|isuzu|jaguar|land\s*rover|citroen|dodge|rivian|lucid|polestar|"
    r"changan|geely|byd|jetour|tiggo|chery|rolls[ -]?royce|bentley|maserati|"
    r"lamborghini|ferrari|mustang|escalade|corolla|camry|civic|accord|gle|glc|gls|g[ -]?class|"
    r"s[ -]?class|c[ -]?class|e[ -]?class|gle\s*\d+|glc\s*\d+|rav4|hilux|prado|"
    r"mini\s*cooper|camaro|rx\s*\d+|gx\s*\d+)\b", re.IGNORECASE,
)
_FOLLOW_UP = re.compile(
    r"\b(?:cheaper|less expensive|more expensive|lower budget|higher budget|"
    r"lower mileage|higher mileage|newer|older|foreign[ -]?used|nigerian[ -]?used|"
    r"automatic|manual|petrol|diesel|electric|hybrid|4matic|"
    r"more listings|same search|"
    r"naira|ngn|usd|dollars?|pounds?|miles?|kilomet(?:er|re)s?|km|"
    r"budget|mileage|location|transmission|colour|color|price|year)\b", re.IGNORECASE,
)
_OFF_TOPIC = re.compile(
    r"\b(?:weather|forecast|football|soccer|basketball|politics|election|movie|music|"
    r"song|poem|joke|recipe|cooking|house|apartment|bitcoin|crypto|stocks|stock market|"
    r"president|homework|essay|flight|flights|meeting|medicine|medication|"
    r"(?:drink|drinking|bottled)\s+water|bread)\b", re.IGNORECASE,
)
_OTHER_PRICE_SUBJECT = re.compile(
    r"\b(?:price|cost)\s+of\s+(?!(?:it|this|that|these|those|them|the\s+(?:car|vehicle|listing))\b)\w+",
    re.IGNORECASE,
)
_KNOWN_LOCATION = (
    r"(?:lagos|abuja|lekki|ikeja|ibadan|port\s+harcourt|london|dubai|benin\s+city|"
    r"enugu|kano|kaduna|abeokuta|asaba|owerri|ogun|oyo|rivers|nigeria|nairobi|accra)"
)
_LOCATION = re.compile(
    rf"^(?:(?:in|near|around)\s+)?{_KNOWN_LOCATION}"
    rf"(?:(?:\s*,\s*|\s+){_KNOWN_LOCATION}){{0,2}}(?:\s+(?:only|please))?[.!]?$",
    re.IGNORECASE,
)
_LOCATION_WORD = r"[^\W\d_]+(?:[.'’\-][^\W\d_]+)*\.?"
_LOCATION_ANSWER = re.compile(
    rf"^{_LOCATION_WORD}(?:\s*(?:,|\s)\s*{_LOCATION_WORD}){{0,5}}[.!]?$", re.IGNORECASE,
)
_LOCATION_INTRO = re.compile(
    r"^(?:i\s+live\s+in|i(?:'m| am)\s+(?:based\s+)?(?:in|near|around)|"
    r"(?:my\s+)?(?:city|location)\s+is|(?:search|look)\s+(?:in|near|around))\s+", re.IGNORECASE,
)
_LOCATION_BUDGET = re.compile(
    r"(?:[₦$£]\s*\d[\d,.]*\s*(?:million|thousand|m|k)?|"
    r"(?<!\w)\d[\d,.]*\s*(?:million|thousand|m|k)\b)", re.IGNORECASE,
)
_NON_LOCATION_START = re.compile(
    r"^(?:(?:please|hey|hi)\s+)?(?:what|where|when|who|why|how|which|whose|"
    r"can|could|would|should|will|do|does|did|is|are|am|i|we|you|"
    r"tell|write|give|show|explain|calculate|say|sing|translate|make|buy|"
    r"help|remind|search|find|hello|thanks|thank)\b", re.IGNORECASE,
)
_SHORT_CLARIFICATION = re.compile(
    r"^(?:yes|no|either|both|any|none|used|new|black|white|grey|gray|silver|blue|red|"
    r"(?:₦|\$|£)?\s*\d[\d,.]*(?:\s*(?:m|million|k|thousand|km|miles?|naira|ngn|usd|dollars?))?)$",
    re.IGNORECASE,
)
_SCHEDULE = re.compile(
    r"\b(?:schedul(?:e|ed|ing)|daily|every\s+day|each\s+day|once\s+(?:a|per)\s+day|"
    r"(?:every|each)\s+(?:morning|afternoon|evening|night)|every\s+24\s+hours|once\s+daily|"
    r"every\s+weekday|weekdays?|weekly|every\s+week|once\s+(?:a|per)\s+week|"
    r"every\s+(?:monday|tuesday|wednesday|thursday|friday|saturday|sunday)|every\s+\d+\s+days?)\b", re.IGNORECASE,
)
_SEARCH_REFERENCE = re.compile(r"\b(?:search(?:es)?|results?|listings?|matches|this|that|it|these|those|them|same|one)\b", re.IGNORECASE)
_SCHEDULE_TIME = re.compile(
    r"^(?:(?:at|around|about)\s+)?(?:[01]?\d|2[0-3])(?::[0-5]\d)?\s*(?:a\.?m\.?|p\.?m\.?)?"
    r"(?:\s+(?:in\s+the\s+)?(?:morning|afternoon|evening|night))?(?:\s+please)?[.!?]?$",
    re.IGNORECASE,
)
_TIMED_REQUEST = re.compile(
    r"\b(?:send|notify|remind|check|update|look|run|repeat|search|find)\b.*\b(?:at|by|around)\s+"
    r"(?:[01]?\d|2[0-3])(?::[0-5]\d\s*(?:am|pm)?|\s*(?:am|pm))\b", re.IGNORECASE,
)
_UNSUPPORTED_SCHEDULE = re.compile(
    r"\b(?:weekdays?|weekends?|weekly|every\s+week|once\s+(?:a|per)\s+week|every\s+monday|every\s+tuesday|"
    r"every\s+wednesday|every\s+thursday|every\s+friday|every\s+saturday|every\s+sunday|"
    r"tomorrow|next\s+week|starting\s+next|beginning\s+next|from\s+next|"
    r"every\s+(?:[2-9]|\d{2,})\s+days?|twice|multiple\s+times|except\s+on|except\s+(?:weekends?|weekdays?))\b", re.IGNORECASE,
)
_AMBIGUOUS_TIME = re.compile(r"\b(?:at|by|around)\s+([1-9]|1[0-2])(?::[0-5]\d)?\b", re.IGNORECASE)


def is_car_related(text: str, *, has_car_context: bool = False, awaiting_clarification: bool = False) -> bool:
    """Conservatively accept vehicle terms and recognizable search refinements."""
    text = " ".join(text.split())
    if not text:
        return False
    if _CAR_TERMS.search(text):
        return True
    if _OFF_TOPIC.search(text) or _OTHER_PRICE_SUBJECT.search(text):
        return False
    if has_car_context and _FOLLOW_UP.search(text):
        return True
    if has_car_context and _LOCATION.fullmatch(text):
        return True
    if has_car_context:
        # A place can also change an existing search after results have been
        # returned.  The model still decides whether an ambiguous short phrase
        # is actually a location; this gate must not be limited to a city list.
        location = _LOCATION_INTRO.sub("", text).strip()
        # A user can answer a location and optional budget in one message.
        location = _LOCATION_BUDGET.sub(" ", location).strip(" ,.;-!")
        if (len(location) <= 100 and not _NON_LOCATION_START.match(location)
                and _LOCATION_ANSWER.fullmatch(location)):
            return True
    return bool(has_car_context and _SHORT_CLARIFICATION.fullmatch(text))


def may_be_car_related(text: str, *, has_car_context: bool = False, awaiting_clarification: bool = False) -> bool:
    """Let the assistant resolve uncertainty instead of requiring a known model name.

    The local check is intentionally only a fast rejection of recognizable
    unrelated topics. Unknown makes, model names, and search wording should
    reach the assistant, whose instructions enforce the actual scope.
    """
    text = " ".join(text.split())
    if not text:
        return False
    if is_car_related(text, has_car_context=has_car_context, awaiting_clarification=awaiting_clarification):
        return True
    return not bool(_OFF_TOPIC.search(text))


def is_schedule_request(text: str, *, has_car_context: bool = False) -> bool:
    """Recognize scheduling language without sending unrelated messages to the model."""
    text = " ".join(text.split())
    if not (_SCHEDULE.search(text) or _TIMED_REQUEST.search(text)):
        return False
    if _CAR_TERMS.search(text):
        return True
    if _OFF_TOPIC.search(text):
        return False
    # A request to find an unfamiliar model can still be a scheduled search.
    # The scheduling assistant validates the criteria before creating a job.
    if re.search(r"\b(?:find|look\s+for)\b", text, re.IGNORECASE):
        return True
    if _SEARCH_REFERENCE.search(text):
        return has_car_context or bool(re.search(r"\bsearch(?:es)?\b", text, re.IGNORECASE))
    if has_car_context and re.search(
        r"\b(?:(?:send|notify|text|message|update|remind)\s+(?:me|us)|let\s+me\s+know|"
        r"keep\s+me\s+(?:posted|updated)|keep\s+(?:looking|searching|checking))\b",
        text, re.IGNORECASE,
    ):
        return True
    # 'Every morning at 7' can refer to a search already discussed.
    standalone = re.fullmatch(
        r"(?:please\s+)?(?:every\s+day|daily|(?:every|each)\s+(?:morning|afternoon|evening|night))"
        r"(?:\s+(?:at|around|by)\s+(.+?))?[.!]?", text, re.IGNORECASE,
    )
    time_first = re.fullmatch(
        r"(?:please\s+)?(?:at|around|by)\s+(.+?)\s+(?:every\s+day|each\s+day|daily|"
        r"(?:every|each)\s+(?:morning|afternoon|evening|night))(?:\s+please)?[.!]?", text, re.IGNORECASE,
    )
    return bool(has_car_context and (
        (standalone and (not standalone.group(1) or _SCHEDULE_TIME.fullmatch(standalone.group(1))))
        or (time_first and _SCHEDULE_TIME.fullmatch(time_first.group(1)))
    ))


def is_schedule_followup(text: str, *, has_car_context: bool = False) -> bool:
    # A pending setup may be waiting for a model, time, or location. Let its
    # interpreter decide whether an otherwise ambiguous answer is relevant.
    return may_be_car_related(text, has_car_context=has_car_context, awaiting_clarification=True)


def unsupported_schedule(text: str) -> bool:
    return bool(_UNSUPPORTED_SCHEDULE.search(text))


def ambiguous_schedule_time(text: str) -> bool:
    """A bare 1–12 o'clock needs AM/PM or a clear part of day."""
    if explicit_schedule_time(text):
        return False
    return bool(_AMBIGUOUS_TIME.search(text) or re.fullmatch(r"\s*(?:at\s+)?(?:[1-9]|1[0-2])(?::[0-5]\d)?[.!?]?\s*", text, re.IGNORECASE))


def explicit_schedule_time(text: str) -> bool:
    return bool(re.search(
        r"(?<![a-z])(?:a\.?m\.?|p\.?m\.?)(?![a-z])|\b(?:morning|afternoon|evening|night|noon|midnight)\b|"
        r"\b(?:0\d|1[3-9]|2[0-3]):[0-5]\d\b|\b(?:at|by|around)\s+(?:1[3-9]|2[0-3])\b",
        text, re.IGNORECASE,
    ))
