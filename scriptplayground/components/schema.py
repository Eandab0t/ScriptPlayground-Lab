"""Discord component identifiers: what Discord defines vs what we build.

Keep Discord's complete known type ids separate from the subset the
ScriptPlayground builder/exporter actually implements. A component id being
documented by Discord does NOT mean ScriptPlayground supports it.
"""

ACTION_ROW = 1
BUTTON = 2
STRING_SELECT = 3
TEXT_INPUT = 4
USER_SELECT = 5
ROLE_SELECT = 6
MENTIONABLE_SELECT = 7
CHANNEL_SELECT = 8
SECTION = 9
TEXT_DISPLAY = 10
THUMBNAIL = 11
MEDIA_GALLERY = 12
FILE = 13
SEPARATOR = 14
CONTAINER = 17
LABEL = 18
FILE_UPLOAD = 19
RADIO_GROUP = 21
CHECKBOX_GROUP = 22
CHECKBOX = 23

MESSAGE_SELECT_TYPES = {STRING_SELECT, USER_SELECT, ROLE_SELECT, MENTIONABLE_SELECT, CHANNEL_SELECT}

# The subset bridge.py / the Embeder exporter can generate today.
BUILDER_SUPPORTED_TYPES = {
    ACTION_ROW,
    BUTTON,
    *MESSAGE_SELECT_TYPES,
    SECTION,
    TEXT_DISPLAY,
    THUMBNAIL,
    MEDIA_GALLERY,
    FILE,
    SEPARATOR,
    CONTAINER,
}

# Every component id Discord currently documents (including modal-only ones
# ScriptPlayground deliberately does not support yet).
DISCORD_KNOWN_TYPES = {
    ACTION_ROW, BUTTON, STRING_SELECT, TEXT_INPUT, USER_SELECT, ROLE_SELECT,
    MENTIONABLE_SELECT, CHANNEL_SELECT, SECTION, TEXT_DISPLAY, THUMBNAIL,
    MEDIA_GALLERY, FILE, SEPARATOR, CONTAINER, LABEL, FILE_UPLOAD,
    RADIO_GROUP, CHECKBOX_GROUP, CHECKBOX,
}

SELECT_OPTIONS_MIN, SELECT_OPTIONS_MAX = 1, 25

# Channel type ids a Channel Select may advertise (bridge.py codegen names them).
CHANNEL_TYPES = {
    0: "text", 1: "private", 2: "voice", 3: "group", 4: "category", 5: "news",
    10: "news_thread", 11: "public_thread", 12: "private_thread", 13: "stage_voice",
    15: "forum", 16: "media",
}
