def test_public_version_comes_from_generated_version():
    import syncengine
    from syncengine._version import __version__ as generated

    assert syncengine.__version__ == generated
