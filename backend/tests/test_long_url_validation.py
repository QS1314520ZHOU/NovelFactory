"""回归：头条来源链接过长报错（Qin 截图）+ 校验错误人话不直出字段名。"""
import pytest

from app.netguard import validate_http_url
from app.routers.toutiao import WorkIn

pytestmark = pytest.mark.anyio


def test_long_source_url_accepted():
    long_url = "https://www.toutiao.com/article/123/?" + "a=1&" * 300  # >500字
    assert len(long_url) > 500
    assert WorkIn(title="南方小姐姐零下20多度穿艾莎裙拍照",
                  work_type="micro", source_url=long_url).source_url == long_url
    assert validate_http_url(long_url) == long_url


def test_source_url_fragment_stripped_not_rejected():
    assert validate_http_url("https://example.com/a?x=1#frag") == \
        "https://example.com/a?x=1"


async def test_validation_error_human_no_field_name(api):
    client, base = api["client"], api["api"]
    r = await client.post(base + "/toutiao/works",
                          json={"title": "t", "source_url": "x" * 5000})
    assert r.status_code == 422
    detail = r.json()["detail"]
    assert "source_url" not in detail and "来源链接" in detail
