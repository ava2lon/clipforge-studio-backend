import pytest

from renderer.security import is_allowed_supabase_storage_url


@pytest.mark.parametrize("url", [
    "https://project.supabase.co/storage/v1/object/sign/videos/source.mp4?token=abc",
    "https://project-123.supabase.co/storage/v1/object/sign/bucket/path.mp4?token=abc",
    "https://project.supabase.co:443/storage/v1/object/sign/bucket/path.mp4?token=abc",
])
def test_accepts_valid_signed_storage_urls(url):
    assert is_allowed_supabase_storage_url(url)


@pytest.mark.parametrize("url", [
    "http://project.supabase.co/storage/v1/object/sign/bucket/path.mp4?token=abc",
    "https://project.supabase.co:444/storage/v1/object/sign/bucket/path.mp4?token=abc",
    "https://user:pass@project.supabase.co/storage/v1/object/sign/bucket/path.mp4?token=abc",
    "https://project.supabase.co/storage/v1/object/sign/bucket/path.mp4#fragment",
    "https://project.supabase.co/rest/v1/users",
    "https://project.supabase.co.evil.test/storage/v1/object/sign/bucket/path.mp4",
    "https://.supabase.co/storage/v1/object/sign/bucket/path.mp4",
    "https://project.supabase.co/storage/v1/object/sign/",
])
def test_rejects_unsafe_or_non_storage_urls(url):
    assert not is_allowed_supabase_storage_url(url)


@pytest.mark.parametrize("url", [
    "https://project.supabase.co/storage/v1/object/sign/brand-assets/123e4567-e89b-12d3-a456-426614174000/brand-kit/123e4567-e89b-12d3-a456-426614174001.png?token=short-lived",
    "https://project-123.supabase.co:443/storage/v1/object/sign/brand-assets/123e4567-e89b-12d3-a456-426614174000/brand-kit/123e4567-e89b-12d3-a456-426614174001.webp?token=short-lived",
])
def test_accepts_only_signed_private_brand_asset_urls(url):
    from renderer.security import is_allowed_brand_logo_url

    assert is_allowed_brand_logo_url(url)


@pytest.mark.parametrize("url", [
    "http://project.supabase.co/storage/v1/object/sign/brand-assets/123e4567-e89b-12d3-a456-426614174000/brand-kit/123e4567-e89b-12d3-a456-426614174001.png?token=x",
    "https://project.supabase.co/storage/v1/object/sign/generated-clips/123e4567-e89b-12d3-a456-426614174000/brand-kit/123e4567-e89b-12d3-a456-426614174001.png?token=x",
    "https://project.supabase.co/storage/v1/object/sign/brand-assets/123e4567-e89b-12d3-a456-426614174000/brand-kit/123e4567-e89b-12d3-a456-426614174001.svg?token=x",
    "https://project.supabase.co/storage/v1/object/sign/brand-assets/123e4567-e89b-12d3-a456-426614174000/brand-kit/../123e4567-e89b-12d3-a456-426614174001.png?token=x",
    "https://project.supabase.co/storage/v1/object/sign/brand-assets/123e4567-e89b-12d3-a456-426614174000/brand-kit/123e4567-e89b-12d3-a456-426614174001.png",
    "https://attacker.example/storage/v1/object/sign/brand-assets/123e4567-e89b-12d3-a456-426614174000/brand-kit/123e4567-e89b-12d3-a456-426614174001.png?token=x",
])
def test_rejects_non_private_or_untrusted_brand_asset_urls(url):
    from renderer.security import is_allowed_brand_logo_url

    assert not is_allowed_brand_logo_url(url)
