Code the testing pages (docs/testing/jobs-mail-storage.md) add to the notes app: the
`QuoteNote` action, its test and the contract suites. They are not part of the app. `tests/docs/test_testing_examples.py`
copies the app, puts each file where its page says (`quote_action.py` as `actions/quote.py`,
`quote_tests.py` as `tests/test_quote.py`, `contract_tests.py` as `tests/test_contracts.py`), runs
`panther create:mailer Postmark` and runs the project's tests.
