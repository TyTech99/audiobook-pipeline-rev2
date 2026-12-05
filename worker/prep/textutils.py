"""Small text helpers shared by the stages."""


def title_case(text):
    small = {"a", "an", "and", "as", "at", "but", "by", "for", "in", "of", "on", "or", "the", "to"}
    words = text.lower().split()
    out = []
    for i, w in enumerate(words):
        out.append(w if (w in small and 0 < i < len(words) - 1) else w[:1].upper() + w[1:])
    return " ".join(out)