"""Windows Credential Manager, with a throwaway entry. The real key entry is never touched."""
import os
import unittest

from logsentinel import secretstore


@unittest.skipUnless(secretstore.supported(), "needs Windows Credential Manager")
class CredentialManager(unittest.TestCase):
    def setUp(self):
        self.target = f"LogSentinel/unittest-{os.getpid()}"
        self.assertNotEqual(self.target, secretstore.API_KEY_TARGET)
        self.addCleanup(lambda: secretstore.delete(self.target))

    def test_store_read_replace_and_remove(self):
        self.assertEqual(secretstore.read(self.target), "")
        self.assertFalse(secretstore.delete(self.target))
        secretstore.write("first-value-\u0103\u00e9", self.target)
        self.assertEqual(secretstore.read(self.target), "first-value-\u0103\u00e9")
        secretstore.write("second", self.target)
        self.assertEqual(secretstore.read(self.target), "second")
        self.assertTrue(secretstore.delete(self.target))
        self.assertEqual(secretstore.read(self.target), "")


if __name__ == "__main__":
    unittest.main()
