import time

DELAY = 1.2


def _wait():
    time.sleep(DELAY)


def summarize(doc_id, filename, n_pages, length, language, page_from, page_to):
    """Placeholder : le résumé arrive bientôt."""
    _wait()
    return {
        "summary": "Résumé à venir (coming soon).",
        "bullets": [],
        "sources": [],
        "language": language,
        "status": "coming_soon",
    }


def generate_quiz(doc_id, filename, n_questions, difficulty, language):
    """Placeholder : le quiz arrive bientôt."""
    _wait()
    return {
        "questions": [],
        "status": "coming_soon",
    }


def generate_flashcards(doc_id, filename, n_cards, language):
    """Placeholder : les flashcards arrivent bientôt."""
    _wait()
    return {
        "cards": [],
        "status": "coming_soon",
    }


def translate(doc_id, filename, source_lang, target_lang, page_from, page_to):
    """Placeholder : la traduction arrive bientôt."""
    _wait()
    return {
        "original": "",
        "translation": "Traduction à venir (coming soon).",
        "source": {"filename": filename, "pages": ""},
        "status": "coming_soon",
    }
