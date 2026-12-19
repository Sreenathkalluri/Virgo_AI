"""Shared recursive splitting for individual sanitized hotel records."""
from langchain_text_splitters import RecursiveCharacterTextSplitter

CHUNK_SIZE = 700
CHUNK_OVERLAP = 100
CHUNKING_VERSION = 'recursive-records-v2-700-100'

# Preserve record boundaries in callers. Only the body is split; provenance prefixes
# are added afterward. Overlap is a target, not a guaranteed exact character count.
SPLITTER = RecursiveCharacterTextSplitter(
    chunk_size=CHUNK_SIZE,
    chunk_overlap=CHUNK_OVERLAP,
    length_function=len,
    separators=['\n\n', '\n', ', ', ',', ' ', ''],
    keep_separator=True,
    strip_whitespace=False,
    is_separator_regex=False,
)


def split_record_text(text):
    return SPLITTER.split_text(text)
