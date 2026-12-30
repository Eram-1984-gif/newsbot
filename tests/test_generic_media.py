"""Регрессии: служебная обложка издания не заменяет фотографию новости."""
from newsbot.collector import _find_image


def test_kommersant_generic_cover_is_not_article_photo():
    page = ('<meta property="og:image" '
            'content="https://im2.kommersant.ru/SocialPics/9227264_49_0_1547602071">')
    assert _find_image(page, "https://www.kommersant.ru/doc/9227264") is None


def test_kommersant_real_social_photo_is_kept():
    page = ('<meta property="og:image" '
            'content="https://im2.kommersant.ru/SocialPics/9225215_49_3286748_707688243">')
    assert _find_image(page, "https://www.kommersant.ru/doc/9225215") == (
        "https://im2.kommersant.ru/SocialPics/9225215_49_3286748_707688243")
