import unittest

from test.accept_encoding import accepts


class AcceptsTest(unittest.TestCase):

    def test_listed_coding_is_accepted(self):
        self.assertTrue(accepts('gzip, deflate, br', 'br'))
        self.assertTrue(accepts('gzip,deflate,br,zstd', 'br'))
        self.assertTrue(accepts('BR;q=0.5', 'br'))

    def test_unlisted_coding_is_not_accepted(self):
        self.assertFalse(accepts('gzip, deflate', 'br'))
        self.assertFalse(accepts('gzip, deflate, zstd', 'br'))
        self.assertFalse(accepts('*', 'br'))
        self.assertFalse(accepts('gzip, xbr', 'br'))
        self.assertFalse(accepts(None, 'br'))
        self.assertFalse(accepts('', 'br'))

    def test_zero_quality_refuses_the_coding(self):
        self.assertFalse(accepts('br;q=0', 'br'))
        self.assertFalse(accepts('gzip, br; q=0.0', 'br'))


if __name__ == '__main__':
    unittest.main()
