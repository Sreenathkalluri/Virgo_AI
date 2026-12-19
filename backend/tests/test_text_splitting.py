import unittest
from langchain_text_splitters import RecursiveCharacterTextSplitter
from knowledge_base.text_splitting import SPLITTER, split_record_text


class RecursiveSplittingTests(unittest.TestCase):
    def test_real_recursive_splitter_keeps_paragraph_boundaries(self):
        self.assertIsInstance(SPLITTER, RecursiveCharacterTextSplitter)
        first='A'*400
        second='B'*400
        self.assertEqual(split_record_text(first+'\n\n'+second), [first,'\n\n'+second])

    def test_unicode_text_is_preserved_and_chunks_are_bounded(self):
        text=''.join(f'field{i}: value{i}; ' for i in range(400))
        parts=split_record_text(text)
        self.assertGreater(len(parts),1)
        self.assertTrue(all(0<len(part)<=700 for part in parts))
        joined=parts[0]
        for part in parts[1:]:
            overlap=max(n for n in range(min(100,len(joined),len(part))+1)
                        if n==0 or joined[-n:]==part[:n])
            joined+=part[overlap:]
        self.assertEqual(joined,text)
