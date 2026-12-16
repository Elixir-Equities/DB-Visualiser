# Copied verbatim from paisasmart-rm-service:
#   paisasmart_rm_service/utils/chat_masking.py (rm-service commit 4f79b85)
# so the Visualiser hides exactly what the RM portal's live chat hides. Do not
# edit it here: change it in rm-service first, then copy the file over again.
# app/masking/chat_history.py adapts Scylla rows to it.

"""Hide personal data inside chat text before the livechat socket sends it.

The values are not columns of a chat row - they sit inside the message text,
in three shapes, and each needs its own way to be found:

* bot summaries print them after a label: "- *PAN:* ABCDE1234F";
* the user answers a bot question with the bare value: "Rajesh Kumar Sharma";
* values with a fixed shape turn up anywhere: PAN, phone, email.

The labels and questions below are the ones the onboarding and transactions
templates actually send. PAN, account, phone and ID numbers keep their last 3
characters and the investor's own full name stays readable, so an RM can still
confirm who they are talking to; everything else on the list becomes MASK.

data_response is different: it is a structured UserDataResponse, so its
record values are masked by field name rather than found in text.
"""

import json
import re
from typing import Any

MASK = "****"

# How a value is hidden once found.
TAIL = "tail"        # MASK + last 3 characters: PAN, account, phone, ID numbers
FULL = "full"        # MASK, and repeats of it elsewhere in the chat are hidden too
CHOICE = "choice"    # MASK, not hunted elsewhere: "Male" or "Father" are ordinary words
OTP = "otp"          # MASK + last 2 digits of a one-time code: "****56"
VISIBLE = "visible"  # the investor's own name: never hidden
NAME = "name"        # bare "Name:" - the nominee's or guardian's in their block, else the investor's

_TEXT_FIELDS = ("message_text", "translated_message_text")
_ACTION_FIELDS = ("selected_action_key", "translated_selected_action_key")

# Labels bot summaries print before a value, e.g. "- *PAN:* {pan}" and
# "💳 *Account Number*: {account_number}". Checked in order, first match wins.
_LABELS = [
    (VISIBLE, r"full\s+name|investor(?:\s+profile)?\s+name"),
    (NAME, r"name"),
    (TAIL, r"pan(?:\s+(?:card\s+)?(?:number|no\.?))?"),
    (TAIL, r"(?:bank\s+)?(?:account|acc|a/c)\.?\s*(?:number|no\.?)"),
    (TAIL, r"(?:mobile|phone|contact)(?:\s+(?:number|no\.?))?"),
    (TAIL, r"a{1,2}dhaa?r(?:\s+(?:number|no\.?))?"),
    (TAIL, r"(?:passport|driving\s+licen[cs]e|folio|demat)(?:\s+(?:number|no\.?|id))?"),
    (TAIL, r"identity"),  # nominee's ID, printed as "Identity: PAN: ABCDE1234F"
    (FULL, r"date\s+of\s+birth|birth\s*date|d\.?o\.?b\.?"),
    (FULL, r"e-?mail(?:\s+(?:address|id))?|(?:permanent\s+|correspondence\s+)?address"),
    (FULL, r"(?:father|mother|spouse)(?:['’]?s)?\s+name"),
    (FULL, r"(?:nominee|guardian)(?:['’]s)?(?:\s+guardian(?:['’]s)?)?\s+name"),
    # the account holder is the investor, so this is their own name
    (VISIBLE, r"(?:bank\s+)?account\s+holders?(?:['’]s)?(?:\s+name)?|account\s+name"),
    (FULL, r"ifsc(?:\s+code)?|micr(?:\s+code)?|branch(?:\s+name)?|customer\s+id"),
    (FULL, r"(?:account\s+)?opening\s+date|currency|purpose|facility"),
    (CHOICE, r"(?:nominee\s+)?relation(?:ship)?|gender|marital\s+status|nationality|tax\s+status"),
    (CHOICE, r"(?:country|place)\s+of\s+birth|birth\s*place|(?:nominee\s+)?minor|risk\s+(?:score|profile)"),
    (CHOICE, r"occupation(?:\s+(?:status|type))?|(?:gross\s+|annual\s+)?income(?:\s+(?:range|slab))?"),
    (CHOICE, r"source\s+of\s+(?:wealth|income|funds)|interest\s+rate"),
    (CHOICE, r"politic(?:al|ally)\s+expos(?:ure|ed)(?:\s+person)?|pep(?:\s+(?:status|exposure))?"),
]
_LABEL_KINDS = [(kind, re.compile(pattern, re.IGNORECASE)) for kind, pattern in _LABELS]

# The label must open its line (after bullets, emoji and bold marks), so the
# "Name" in "*Fund Name*:" or "*Full Name:*" is never read as a bare "Name:".
_LABEL_RE = re.compile(
    r"^(?P<head>[^\w\n]*(?P<label>" + "|".join(p for _, p in _LABELS) + r")"
    r"[ \t]*\**[ \t]*[:：][ \t]*\**[ \t]*)(?P<value>[^\n]*[^\s*])",
    re.IGNORECASE | re.MULTILINE,
)

# Raw column names, for a message that prints a record as "pan_number: ..." or JSON.
_KEYS = {
    **dict.fromkeys((
        "contact_profile_phone_number", "authorization_phone_number", "mobile_number",
        "nominee_phone_number", "nominee_guardian_phone_number",
        "pan_number", "aadhaar_number", "bank_account_number", "folio_no", "demat_id",
    ), TAIL),
    **dict.fromkeys((
        "email_address", "date_of_birth", "father_name", "mother_name", "spouse_name",
        "bank_account_ifsc", "nominee_name", "nominee_dob",
        "nominee_email_address", "nominee_guardian_name", "nominee_guardian_email_address",
        "nominee_address", "nominee_guardian_address", "customer_id",
        "ifsc_code", "micr_code", "opening_date", "journey_url", "raw_webhook_payload",
    ), FULL),
    **dict.fromkeys((
        "country_of_birth", "place_of_birth", "gross_income", "occupation_status",
        "source_of_wealth", "tax_status", "pep_exposure", "marital_status", "risk_score",
        "nominee_relation", "nominee_minor", "nominee_identity_option",
        "nominee_guardian_identity_option", "account_age_in_days", "balance_datetime",
        "exchange_rate", "data_consumer", "acc_type", "pending_transaction_type",
        "interest_rate", "disbursal_date", "maturity_date",
    ), CHOICE),
    **dict.fromkeys(("investor_profile_name", "bank_account_holder_name", "account_holders"), VISIBLE),
}
_KEY_RE = re.compile(
    r"(?P<head>(?<!\w)[\"']?(?P<key>" + "|".join(sorted(_KEYS, key=len, reverse=True)) + r")"
    r"[\"']?[ \t]*[:=][ \t]*[\"']?)(?P<value>[^\"'\n,;{}\[\]]*[^\"'\n,;{}\[\]\s])",
    re.IGNORECASE,
)

# Data responses name record fields with short keys (the ones labelled in
# paisasmart_utilities/data/udr.py) instead of column names. Fields not listed
# are shown: the IDs, statuses, dates and failure codes kept for debugging.
# Holdings and transactions show only their identifiers and dates, so their
# remaining fields are listed here too.
_DATA_KEYS = {
    **_KEYS,
    **dict.fromkeys((
        "pan", "aadhaar", "phone", "auth_phone", "account_number", "folio_number",
        "identity_id", "guardian_phone", "guardian_identity_id",
    ), TAIL),
    **dict.fromkeys((
        "email", "dob", "address", "ifsc", "branch", "guardian_name",
        "guardian_email", "guardian_address", "counter_party", "narration", "facility",
    ), FULL),
    **dict.fromkeys((
        "gender", "occupation", "income_slab", "nationality", "relation", "relationship",
        "is_minor", "identity_option", "guardian_identity_option", "category_id",
        "isin_description", "scheme_type", "ratings", "return_quartile",
    ), CHOICE),
    "holder_name": VISIBLE,
    "name": NAME,
}
# consent_journey keeps these parts of each consent handle and masks the rest.
_NESTED_SHOW = {"consent_handles": frozenset({"account_type", "consent_handle", "consent_expiry"})}
# A record with any of these is a nominee's, so its "name" is the nominee's too.
_NOMINEE_HINTS = frozenset({"relation", "relationship", "is_minor", "identity_option", "guardian_name"})

# What a bot question asks for, so the user's bare reply to it can be hidden.
# Onboarding words these either plainly ("enter the *bank account number*") or
# with the raw entity name ("enter the *nominee_pan*"), hence [ _] between words.
# A sentence only counts as a question if it reads like one - otherwise a
# summary line such as "Date of Birth: ..." would hide the "Proceed" tap after it.
_SENTENCE_RE = re.compile(r"(?<=[.?!])\s+|\n+")
_ASK_RE = re.compile(
    r"\?|please|kindly|(?:could|can|would) you|let (?:us|me) know|(?<![a-z])are you"
    r"|(?<![a-z])(?:in)?valid|correct|^\W*(?:enter|provide|share|type|select|choose|send|give|tell)(?![a-z])"
)
_OTP_RE = re.compile(r"(?<![a-z])otp(?![a-z])")
_OTP_CODE_RE = re.compile(r"(?<!\d)\d{4,8}(?!\d)")
_CUES = [(kind, re.compile(pattern)) for kind, pattern in (
    (FULL, r"(?:father|mother|spouse)(?:'?s)?[ _](?:correct[ _])?name"),
    (FULL, r"(?:nominee|guardian)(?:'?s)?[ _](?:guardian(?:'?s)?[ _])?name|name for (?:your|the) nominee"),
    (VISIBLE, r"account[ _]holder|account[ _]name|name as per your bank"),
    (VISIBLE, r"your (?:full[ _])?name(?![a-z_])|(?<![a-z])full[ _]name"),
    (FULL, r"date[ _]of[ _]birth|birth[ _]?date|(?<![a-z])dob(?![a-z])"),
    (TAIL, r"(?<![a-z])pan(?![a-z])(?! card)"),
    (TAIL, r"account[ _](?:number|no)(?![a-z])"),
    (TAIL, r"(?<![a-z])(?:mobile|phone)(?![a-z])|\d+[- ]digit (?:mobile )?number"),
    (TAIL, r"(?<![a-z])a{1,2}dhaa?r(?![a-z])(?! card)"),
    (TAIL, r"passport|driving[ _]licen[cs]e"),
    (FULL, r"e-?mail|ifsc|(?<![a-z])address(?![a-z])"),
    (CHOICE, r"gender|marital|nationality|citizen|tax[ _]status|income|occupation|area of work"),
    (CHOICE, r"politic|source of wealth|(?:country|place) of birth|relation"
             r"|select your nominee(?!')|identification|which id(?![a-z])"),
)]

# Values with a fixed shape. URLs are skipped so a long number in a link can't break it.
_URL_RE = re.compile(r"(https?://\S+|www\.\S+)", re.IGNORECASE)
_EMAIL_RE = re.compile(r"[\w.%+-]+@[\w-]+(?:\.[\w-]+)*\.[a-z]{2,}", re.IGNORECASE)
_PAN_RE = re.compile(r"(?<![a-z0-9])[a-z]{5}\d{4}[a-z](?![a-z0-9])", re.IGNORECASE)
_IFSC_RE = re.compile(r"(?<![a-z0-9])[a-z]{4}0[a-z0-9]{6}(?![a-z0-9])", re.IGNORECASE)
_AADHAAR_RE = re.compile(r"(?<!\d)\d{4}[ -]\d{4}[ -]\d{4}(?!\d)")
_PHONE_RE = re.compile(r"(?<![\w+])(?:\+?91[ -]?)?[6-9]\d{4}[ -]?\d{5}(?!\d)")
_ACCOUNT_RE = re.compile(r"(?<!\w)\d{9,18}(?!\w|[.,]\d)")
# a code printed after the word, e.g. "Your OTP is 123456" or "OTP: 1234"
_OTP_VALUE_RE = re.compile(r"(?P<head>(?<![a-z])otp(?![a-z])[^\d\n]{0,20})(?P<code>\d{4,8})(?!\d)", re.IGNORECASE)
# Bot text is rendered as WhatsApp markdown: a bold PAN "*ABCDE1234F*" masked in
# place becomes "*****34F*", one asterisk run that shows up literally. Drop the
# bold marks around a masked value instead.
_BOLD_MASK_RE = re.compile(r"(?<![*\w])\*([^\s*]*)\*{4}([^\s*]*)\*(?![*\w])")

_NOMINEE_RE = re.compile(r"nominee|guardian", re.IGNORECASE)
_PLACEHOLDERS = {"none", "null", "n/a", "not available"}


def _tail(value: str) -> str:
    """MASK plus the last 3 characters of an ID number. Values too short to
    keep a tail safely, or with no digit (an ID type such as "Aadhaar"), get
    MASK alone."""
    chars = re.sub(r"[\W_]", "", value)
    if len(chars) < 7 or not any(c.isdigit() for c in chars):
        return MASK
    return MASK + chars[-3:]


def _load_json(raw: Any) -> Any:
    """data_response as stored: JSON text from Scylla, or already parsed.
    None when it isn't JSON at all."""
    if isinstance(raw, (dict, list)):
        return raw
    if isinstance(raw, str) and raw:
        try:
            return json.loads(raw)
        except ValueError:
            return None
    return None


def _hide(value: str, kind: str) -> str:
    if kind == TAIL:
        return _tail(value)
    if kind == OTP:
        return _OTP_CODE_RE.sub(lambda m: MASK + m[0][-2:], value)
    return MASK


def _label_kind(label: str) -> str:
    for kind, pattern in _LABEL_KINDS:
        if pattern.fullmatch(label):
            return kind
    return FULL


def _asked_for(bot_text: str | None) -> str | None:
    """The kind of value the bot's message asked for, judged from its last
    question, or None when it didn't ask for anything on the list."""
    if not bot_text:
        return None
    text = bot_text.lower().replace("*", "").replace("’", "'")
    mentions_otp = bool(_OTP_RE.search(text))
    for sentence in reversed(_SENTENCE_RE.split(text)):
        if not _ASK_RE.search(sentence):
            continue
        # checked first: "enter the sms_otp sent to your mobile number" is an OTP
        # question, not a phone one
        if _OTP_RE.search(sentence):
            return OTP
        for kind, cue in _CUES:
            if cue.search(sentence):
                return kind
        # the OTP is named in one sentence and asked for in the next: "I've sent an
        # OTP to your phone. Please share it."
        if mentions_otp:
            return OTP
    return None


def _mask_action(action, kind: str) -> None:
    # The id can carry the answer too ("gender_male"), not just the title.
    if isinstance(action, dict):
        for key in ("id", "title", "description"):
            if action.get(key):
                # after an OTP question only the digits go, so "Resend OTP" stays readable
                action[key] = _hide(action[key], kind) if kind == OTP else MASK


class ChatMasker:
    """Masks the rows of one livechat connection.

    Keep one per socket: a bare reply can only be read against the bot
    question before it, and that question may have gone out in an earlier
    poll. Values found once - a nominee's name, an account number - are also
    hidden where they come back, in the translated text or a later message.
    """

    def __init__(self) -> None:
        self._last_bot_text: str | None = None
        self._known: dict[str, str] = {}  # casefolded value -> TAIL / FULL
        self._visible: set[str] = set()   # the investor's own name
        self._known_re: re.Pattern | None = None

    def mask_rows(self, rows: list[dict]) -> None:
        """Mask JSON-encoded chat rows in place. Rows must be oldest first."""
        data_responses: dict[int, Any] = {}  # row index -> parsed, masked data_response

        # Labels, replies and data responses go first so every value they
        # reveal is known before the free-text pass looks for repeats.
        for i, row in enumerate(rows):
            asked = None
            if row.get("role") == "user":
                asked = _asked_for(self._last_bot_text)
            elif row.get("message_text"):
                self._last_bot_text = row["message_text"]

            for field in _TEXT_FIELDS:
                text = row.get(field)
                if isinstance(text, str) and text:
                    row[field] = self._mask_reply(text, asked) if asked else self._mask_labels(text)

            if asked and asked != VISIBLE:
                for field in _ACTION_FIELDS:
                    _mask_action(row.get(field), asked)

            data = _load_json(row.get("data_response"))
            if data is not None:
                entity = data.get("data_entity") if isinstance(data, dict) else None
                data_responses[i] = self._mask_data(data, bool(_NOMINEE_RE.search(str(entity or ""))))
            elif isinstance(row.get("data_response"), str):
                row["data_response"] = self._mask_labels(row["data_response"])

        for i, row in enumerate(rows):
            for field in _TEXT_FIELDS:
                text = row.get(field)
                if isinstance(text, str) and text:
                    row[field] = self._mask_free_text(text)

            if i in data_responses:
                data = data_responses[i]
                if isinstance(data, dict) and isinstance(data.get("body_text"), str):
                    data["body_text"] = self._mask_free_text(data["body_text"])
                # Sent back in the shape it came in: Scylla stores it as JSON text.
                if isinstance(row["data_response"], str):
                    data = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
                row["data_response"] = data
            elif isinstance(row.get("data_response"), str) and row["data_response"]:
                row["data_response"] = self._mask_free_text(row["data_response"])

    def _mask_data(self, value: Any, about_nominee: bool) -> Any:
        """Mask a parsed data response by field name, at any depth - the
        record values sit in data_record_values[].values."""
        if isinstance(value, dict):
            nominee = about_nominee or not _NOMINEE_HINTS.isdisjoint(value)
            return {key: self._mask_field(key, item, nominee) for key, item in value.items()}
        if isinstance(value, list):
            return [self._mask_data(item, about_nominee) for item in value]
        return value

    def _mask_field(self, key: str, value: Any, nominee: bool) -> Any:
        if value is None or value == "":
            return value  # an empty field stays visibly empty, not "hidden"
        key = key.lower()
        if key == "body_text" and isinstance(value, str):
            return self._mask_labels(value)
        if key in _NESTED_SHOW and isinstance(value, list):
            show = _NESTED_SHOW[key]
            return [
                {k: v if k in show or v in (None, "") else MASK for k, v in item.items()}
                if isinstance(item, dict) else MASK
                for item in value
            ]

        kind = _DATA_KEYS.get(key)
        if kind == NAME:
            kind = FULL if nominee else VISIBLE
        if kind is None or kind == VISIBLE:
            if kind == VISIBLE and isinstance(value, str):
                self._remember(value, VISIBLE)
            return self._mask_data(value, nominee)

        scalar = isinstance(value, (str, int, float)) and not isinstance(value, bool)
        if scalar:
            self._remember(str(value), kind)
        return _tail(str(value)) if kind == TAIL and scalar else MASK

    def _mask_reply(self, text: str, kind: str) -> str:
        self._remember(text, kind)
        return text if kind == VISIBLE else _hide(text, kind)

    def _mask_labels(self, text: str) -> str:
        def hide(match: re.Match, kind: str) -> str:
            if kind == NAME:
                # the nominee's name only inside a nominee block, which opens with a
                # heading naming the nominee: "the nominee information ...\n📝 Name: ..."
                # A "Name:" printed before any mention of a nominee is the investor's.
                kind = FULL if _NOMINEE_RE.search(text, 0, match.start()) else VISIBLE
            value = match["value"]
            self._remember(value, kind)
            return match.group(0) if kind == VISIBLE else match["head"] + _hide(value, kind)

        text = _LABEL_RE.sub(lambda m: hide(m, _label_kind(m["label"])), text)
        return _KEY_RE.sub(lambda m: hide(m, _KEYS[m["key"].lower()]), text)

    def _mask_free_text(self, text: str) -> str:
        parts = _URL_RE.split(text)
        for i in range(0, len(parts), 2):  # odd parts are the URLs themselves
            parts[i] = self._mask_segment(parts[i])
        return "".join(parts)

    def _mask_segment(self, text: str) -> str:
        if self._known:
            text = self._known_pattern().sub(
                lambda m: _hide(m.group(0), self._known.get(m.group(0).casefold(), FULL)), text
            )
        text = _EMAIL_RE.sub(MASK, text)
        text = _IFSC_RE.sub(MASK, text)
        text = _OTP_VALUE_RE.sub(lambda m: m["head"] + _hide(m["code"], OTP), text)
        for pattern in (_PAN_RE, _AADHAAR_RE, _PHONE_RE, _ACCOUNT_RE):
            text = pattern.sub(lambda m: _tail(m.group(0)), text)
        return _BOLD_MASK_RE.sub(lambda m: m[1] + MASK + m[2], text)

    def _remember(self, value: str, kind: str) -> None:
        key = value.strip().casefold()
        if kind == VISIBLE:
            # The investor's own name: shown where it is printed, and never hunted
            # through the rest of the chat, even if a FULL match saw it first.
            self._visible.add(key)
            if self._known.pop(key, None):
                self._known_re = None
        elif (kind in (FULL, TAIL) and len(key) >= 4 and key not in _PLACEHOLDERS
                and key not in self._visible and key not in self._known and MASK not in key):
            self._known[key] = kind
            self._known_re = None

    def _known_pattern(self) -> re.Pattern:
        if self._known_re is None:
            values = "|".join(re.escape(v) for v in sorted(self._known, key=len, reverse=True))
            self._known_re = re.compile(rf"(?<!\w)(?:{values})(?!\w)", re.IGNORECASE)
        return self._known_re
