"""The HTML subset shared by outreach templates, approvals and Gmail delivery."""
import re
from html.parser import HTMLParser

import nh3
from django.core.exceptions import ValidationError

BLOCKS = {'p', 'div', 'blockquote', 'h2', 'h3', 'ol', 'ul', 'li'}
TAGS = BLOCKS | {'a', 'br', 'strong', 'b', 'em', 'i', 'u', 's', 'strike'}
LINK = re.compile(r'(?:https?://|mailto:|tel:)[^\s<>"{}]+', re.I)
LINK_PLACEHOLDER = re.compile(r'{{\s*(epk_url|band_website)\s*}}')


def sanitize(source, *, template=False):
    def link(tag, attr, value):
        if template and (match := LINK_PLACEHOLDER.fullmatch(value)):
            return '{{' + match[1] + '}}'
        return value if LINK.fullmatch(value) else None

    return nh3.clean(source, tags=TAGS, attributes={'a': {'href'}}, attribute_filter=link,
                     url_schemes={'http', 'https', 'mailto', 'tel'}, link_rel=None)


class _MessageText(HTMLParser):
    """Read sanitized HTML. Keep link destinations and whole blocks for paragraph selection."""

    def __init__(self, source):
        super().__init__()
        self.parts = []
        self.has_text = False
        self.lists = []
        self.depth = 0
        self.cuts = [0]
        self.lines = [0] + [m.end() for m in re.finditer('\n', source)]
        self.feed(source)
        self.close()
        self.cuts.append(len(source))

    def source_offset(self):
        line, column = self.getpos()
        return self.lines[line - 1] + column

    def handle_starttag(self, tag, attrs):
        if tag == 'br':
            self.parts.append('\n')
            return
        if tag in BLOCKS:
            if not self.depth:
                self.cuts.append(self.source_offset())
            self.parts.append('\n')
        self.depth += 1
        if tag == 'a':
            self.href = dict(attrs).get('href')
            self.label = len(self.parts)
        elif tag in ('ol', 'ul'):
            self.lists.append(1 if tag == 'ol' else None)
        elif tag == 'li':
            if self.lists and self.lists[-1]:
                self.parts.append(f'{self.lists[-1]}. ')
                self.lists[-1] += 1
            else:
                self.parts.append('• ')

    def handle_endtag(self, tag):
        self.depth -= 1
        if tag == 'a' and self.href and ''.join(self.parts[self.label:]).strip() != self.href:
            self.parts.append(f' ({self.href})')
        if tag in ('ol', 'ul'):
            self.lists.pop()
        if tag in BLOCKS:
            self.parts.append('\n' if tag != 'li' else '')
            if not self.depth:
                self.cuts.append(self.source_offset() + len(tag) + 3)

    def handle_data(self, data):
        if data.strip():
            self.has_text = True
        self.parts.append(re.sub(r'[ \n\r\t]+', ' ', data))

    def text(self):
        value = re.sub(r' *\n *', '\n', ''.join(self.parts))
        return re.sub(r'\n{3,}', '\n\n', value).strip()


def plain_text(source):
    return _MessageText(source).text()


def paragraphs(source):
    cuts = _MessageText(source).cuts
    blocks = [source[start:end].strip() for start, end in zip(cuts, cuts[1:])]
    return [block for block in blocks if block and plain_text(block)]


def clean_body(source, *, template=False):
    cleaned = sanitize(source, template=template)
    if not _MessageText(cleaned).has_text:
        raise ValidationError('Enter some text in the message body.')
    if len(cleaned) > 12000:
        raise ValidationError('The formatted body must fit within 12,000 characters including HTML.')
    return cleaned
