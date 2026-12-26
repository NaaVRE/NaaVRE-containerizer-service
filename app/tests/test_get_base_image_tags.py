import os
from unittest.mock import patch

from fastapi.testclient import TestClient

from app.main import app

if os.path.exists('resources'):
    base_path = 'resources'
elif os.path.exists('app/tests/resources/'):
    base_path = 'app/tests/resources/'
client = TestClient(app)


def test_get_base_image_tags():
    labs = ['openlab']
    for lab in labs:
        base_image_tags_response = client.get(
            '/base-image-tags?virtual_lab=' + lab,
            headers={'Authorization': 'Bearer ' + os.getenv('AUTH_TOKEN')},
        )
        tags = base_image_tags_response.json()
        assert tags is not None
        assert isinstance(tags, dict)
        for tag in tags:
            assert 'build' in tags[tag]
            assert 'runtime' in tags[tag]


def test_get_base_image_tags_returns_error_when_base_image_tags_not_found():
    error_message = ('Error loading base image tags from '
                     'https://example.invalid/base-image-tags.json')

    with patch('app.main.BaseImageTags', side_effect=IOError(error_message)):
        base_image_tags_response = client.get(
            '/base-image-tags?virtual_lab=openlab',
            headers={'Authorization': 'Bearer ' + os.getenv('AUTH_TOKEN')},
        )

    assert base_image_tags_response.status_code == 500
    assert base_image_tags_response.json() == {'detail': error_message}
