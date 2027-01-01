"""Small safe Markdown helpers for document producers."""
import re

from .html_text import PageText, extract


def plain_html(value: str) -> str:
    return extract(value.encode("utf-8"))


def markdown_text(value: str) -> str:
    """Escape literal text from untrusted provider fields."""
    return re.sub(r"([\\\x60*_{}\[\]()<>#+\-.!|])", r"\\\1", value)


def article_blocks(value: str) -> str:
    """Accept only structural heading prefixes. Browser snapshots remain untrusted."""
    blocks = []
    for line in value.splitlines():
        line = " ".join(line.split())
        if not line or re.fullmatch(r"#{1,6}", line):
            continue
        heading = re.match(r"#{1,6} ", line)
        prefix = heading[0] if heading else ""
        text = re.sub(r"\\([\\#])", r"\1", line[len(prefix):])
        blocks.append(prefix + markdown_text(text))
    return "\n\n".join(blocks)


class ArticleText(PageText):
    """Inert Substack body. Only block boundaries and heading levels carry syntax."""

    blocks = PageText.blocks | {"h5", "h6", "blockquote", "pre", "figcaption"}

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        super().handle_starttag(tag, attrs)
        if not self.hidden and re.fullmatch("h[1-6]", tag):
            self._append("#" * int(tag[1]) + " ")

    def handle_data(self, data: str) -> None:
        if self.hidden:
            super().handle_data(data)
            return
        # Whitespace in HTML source is not a paragraph boundary.
        super().handle_data(re.sub(r"([\\#])", r"\\\1", re.sub(r"\s+", " ", data)))

    def markdown(self) -> str:
        return (article_blocks("".join(self.main)) if self.prefer_article else "") or article_blocks("".join(self.text))


def article_html(value: str) -> str:
    parser = ArticleText()
    parser.feed(value)
    parser.close()
    return parser.markdown()
