"""Assertions for the public task result dictionary contract."""


async def assert_task_failure(test, awaitable, pattern=None):
    result = await awaitable
    test.assertIsInstance(result, dict)
    test.assertIs(result["success"], False)
    test.assertIsInstance(result["error"], str)
    test.assertTrue(result["error"])
    if pattern is not None:
        test.assertRegex(result["error"], pattern)
    return result
