"""Retrieve hotel context before the one model call needed for a grounded answer."""
import re


from knowledge_base.knowledge import BOOKING_TOOL_NAME, TOOL_NAME, search_knowledge
from chat.llm import grounded_answer

EMBEDDING_TIMEOUT = 8
POLICY_QUESTION = re.compile(
    r"(?:(?:what (?:is|are)|what['’]s|show me|tell me about|explain) "
    r"(?:(?:the|your|this hotel['’]s|the hotel['’]s) )?"
    r"(?:(?!(?:the|your|a) (?:policy|policies|sop)\b)[\w -]{1,70} (?:policy|policies|sop)"
    r"|(?:check[- ]?(?:in|out)|breakfast|pool) (?:time|times|hours))"
    r"|(?:when|what time) (?:is|does) (?:the )?(?:check[- ]?(?:in|out)|breakfast start|pool open)"
    r"|(?:can i|can we) (?:check[- ]?in early|check[- ]?out late|bring (?:a|my|our) (?:dog|pet)))"
    r"[?.!]*",
    re.IGNORECASE,
)
SIMILAR_BOOKINGS = re.compile(
    r"(?:find|show(?: me)?|search for) similar (?:reservations|bookings)"
    r"(?: (?:for|with|based on) [^?\n]{1,180})?[?.!]*",
    re.IGNORECASE,
)
POLICY_TOPIC = re.compile(
    r"\b(?:(?:cancellation|refund|pet|smoking|parking|deposit|checkout|check-in|no-show) polic(?:y|ies)|"
    r"house rules|opening hours|late check(?:out|[ -]out) fee|early check(?:in|[ -]in) fee|"
    r"(?:is|are) (?:breakfast|parking|pets) (?:included|allowed))\b",
    re.IGNORECASE,
)


def knowledge_intent(question):
    if POLICY_QUESTION.fullmatch(question) or POLICY_TOPIC.search(question):
        return "knowledge"
    if SIMILAR_BOOKINGS.fullmatch(question):
        return "bookings"
    return None


def answer_from_knowledge(prop, question, corpus):
    tool = BOOKING_TOOL_NAME if corpus == "bookings" else TOOL_NAME
    result = search_knowledge(prop, {"query": question}, corpus=corpus, embedding_timeout=EMBEDDING_TIMEOUT)
    status = result.get("data") or {"available": False, "error": result.get("error")}
    answer = grounded_answer(
        question, result,
        instructions=(
            "Answer from the selected property's indexed excerpts. If the corpus is missing, "
            "retrieval failed, or the excerpts do not support an answer, describe that limitation. "
            "Describe booking matches only as anonymous profiles. Cite supporting document names."
        ),
    )
    return {"answer": answer, "data_status": {tool: status}}
