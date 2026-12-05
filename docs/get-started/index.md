# Get started

Bast is a Python framework for building an API. You describe your data (**models**), what people can do
with it (**actions**) and who is allowed to (**policies**), and Bast serves all of it over REST
and GraphQL, with accounts, organizations, background jobs, mail and file storage when you switch
them on. This section is how you start.

Bast 2 is `2.0.0.dev0`, installed from a git checkout rather than PyPI. It needs Python 3.12 or newer.

## Pick your path

=== "I am new to web development"

    Go in this order. Each step needs only the one before.

    1. [Web development basics](web-basics.md): requests, status codes, JSON, REST, databases,
       authentication. About 15 minutes of reading.
    2. [Installation](installation.md): put Bast on your machine.
    3. [Quickstart](../quickstart.md): run a finished app and call it, in ten minutes.
    4. [The tutorial](../tutorial/index.md): build a notes app from an empty folder, in 11 chapters.

=== "I have built APIs before"

    1. [Installation](installation.md), then the [Quickstart](../quickstart.md).
    2. [Concepts](../concepts.md): the model, action and policy triad, the pipeline, the features.
    3. Skim [the tutorial](../tutorial/index.md): chapter 4 (Actions) and chapter 5 (Policies) are the
       heart of it, and chapter 7 shows organizations.
    4. Then go to the [Features](../features/index.md) and the [How-to guides](../how-to/index.md).

=== "I am deciding whether to use Bast"

    1. [Concepts](../concepts.md) says what Bast is.
    2. [Architecture](../architecture/index.md) explains the request lifecycle, the single pipeline behind
       both doors, and how organization isolation is enforced.
    3. [Limitations](../limitations.md) lists what Bast does not do, including CORS, rate limits and
       sessions. Read it before you commit.
    4. [Not yet](../project/not-yet.md) lists what is planned.

## What you will have at the end

Following the beginner path to the end of the tutorial, you will have built a **notes app** you
understand line by line:

- notebooks and notes, served over REST and GraphQL from one set of definitions;
- sign-in, with notes private to their author, and a rule that locks a pinned note;
- organizations that share notebooks but never notes, with roles;
- a job that mails a digest when you pin a note, and a nightly clean-up;
- file attachments by signed link;
- 13 automated tests, and the settings for running it on PostgreSQL.

The finished code is in
[`examples/notes`](https://github.com/moluwole/Bast/tree/main/examples/notes) in the repository, and
it is tested, so you can compare your work with it at any chapter.

## Where to get help

- Problems with a command: [Panther CLI troubleshooting](../cli/troubleshooting.md).
- An error message from Bast: each feature page ends with its common errors, and
  [Errors](../reference/errors.md) lists every error code.
- A question or a bug: [open an issue](https://github.com/moluwole/Bast/issues).
