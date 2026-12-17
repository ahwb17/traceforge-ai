


from langchain_text_splitters import CharacterTextSplitter

text = "大家好，我是果立奶优果力，欢迎关注我，让我们一起学习"

text_splitter = CharacterTextSplitter(
    separator="",
    chunk_size=5,
    chunk_overlap=1,
    length_function=len,
    is_separator_regex=False
)

text = text_splitter.split_text(text)
print(text)
