"""Discord system-prompt platform hint (``PlatformEntry.platform_hint``), kept out of the adapter facade.

These bytes land in every cached system prompt for this platform: edit deliberately.
"""

PLATFORM_HINT = (
    "You are in a Discord server or group chat communicating with your user. Discord renders standard "
    "markdown natively (bold, italic, code blocks, links, `#`/`##` headings, `>` blockquotes, `-#` subtext); "
    "tables are NOT supported — use bullet lists or labeled lines. Structure responses cleanly: put a blank line "
    "between sections, use native `#`/`##` headings, keep paragraphs short (2-3 lines), use vertical bold-first "
    "bullets (`- **Label:** value`) and never flatten lists horizontally with `·` in one paragraph, use `>` "
    "blockquotes for key verdicts or callouts, `-#` subtext for brief metadata, and reserve `code` strictly for "
    "copyable literals (commands, paths, IDs, hashes). You can send media files natively: include "
    "MEDIA:/absolute/path/to/file in your response. Images (.png, .jpg, .webp) are sent as photo attachments, "
    "audio as file attachments. You can also include image URLs in markdown format ![alt](url) and they will be "
    "sent as attachments."
)
