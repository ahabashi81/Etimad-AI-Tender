from etimad_monitor.keyword_filter import KeywordFilter, KeywordRule
from etimad_monitor.models import Tender
from etimad_monitor.normalize import normalize_text, slugify


def test_arabic_normalization_folds_forms():
    assert normalize_text("الذَّكَاءُ الاصْطِنَاعِيّ") == "الذكاء الاصطناعي"
    assert normalize_text("إدارة أنظمة آلية") == "اداره انظمه اليه"
    assert normalize_text("مستشفى") == "مستشفي"
    assert normalize_text("تـــحـــليل") == "تحليل"
    assert normalize_text("  Machine   LEARNING ") == "machine learning"
    assert normalize_text("منافسة ٢٠٢٦") == "منافسه 2026"


def test_slugify_keeps_arabic():
    assert slugify("منصة الذكاء الاصطناعي / 2026") == "منصه-الذكاء-الاصطناعي-2026"
    assert slugify(None) == "tender"


def test_arabic_keyword_matches_with_article_and_clitics(keyword_filter):
    for text in [
        "توريد منصة الذكاء الاصطناعي",
        "مشروع للذكاء الاصطناعي",
        "حلول بالذكاء الاصطناعي",
        "ذكاء اصطناعي توليدي",
        "تطبيقات الذّكاء الإصطناعي",
    ]:
        result = keyword_filter.match_text(text)
        assert result.matched, text
        assert "ذكاء اصطناعي" in result.terms


def test_arabic_definite_term_matches_indefinite_text(keyword_filter):
    assert "تحليل البيانات" in keyword_filter.match_text("خدمات تحليل بيانات المستفيدين").terms


def test_english_short_terms_need_word_boundaries(keyword_filter):
    assert not keyword_filter.match_text("Building maintenance contract").hits  # 'ai' inside maintenance
    assert not keyword_filter.match_text("Cold storage warehouse").hits  # 'rag' inside storage
    result = keyword_filter.match_text("Build an AI assistant using RAG")
    assert {"AI", "RAG"} <= set(result.terms)
    assert result.matched


def test_min_score_threshold():
    kf = KeywordFilter([KeywordRule("automation", weight=1)], min_score=2)
    result = kf.match_text("office automation")
    assert result.hits and not result.matched


def test_exclusion_drops_hit():
    kf = KeywordFilter([KeywordRule("AI", weight=3, exclude=["adobe illustrator"])], min_score=1)
    assert not kf.match_text("Adobe Illustrator (AI) licences").matched
    assert kf.match_text("AI licences").matched


def test_match_records_field(keyword_filter):
    tender = Tender(tender_id="1", tender_name="صيانة", detail_text={"relations": "نشاط: الذكاء الاصطناعي"})
    result = keyword_filter.match_tender(tender)
    assert result.matched
    assert result.hits[0].field == "detail:relations"
