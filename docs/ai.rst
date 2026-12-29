.. _ai_services:

AI/Machine Learning Services
=================================================

Superdesk can interact with service analysing article using machine learning.

Analyzing an article
--------------------

A text can be analyzed using following endpoint:

.. autodata:: superdesk.text_checkers.ai.AI_SERVICE_ENDPOINT

.. autoclass:: superdesk.text_checkers.ai.AIService


Manipulating service data
-------------------------

Various data of the services may need to be manipulated, this is done following endpoint:

.. autodata:: superdesk.text_checkers.ai.AI_DATA_OP_ENDPOINT

.. autoclass:: superdesk.text_checkers.ai.AIDataOpService


AI services
-----------

So far, Superdesk supports the following AI Services:


.. autoclass:: superdesk.text_checkers.ai.imatrics.IMatrics


.. _ai_providers_and_actions:

Language model providers and actions
------------------------------------

The ``superdesk.ai`` module holds the language model providers Superdesk sends content to, the
actions built on them (suggest a headline, summarise, rewrite or translate an article), and a log of
every run.

Three resources make it up:

``ai_providers``
    A service and the credentials to reach it. The POC ships one provider type,
    ``openai_compatible``, which covers OpenAI itself as well as OpenRouter, Azure style gateways
    and local runtimes. ``GET /api/ai_providers/<id>/models`` lists the models a stored provider
    offers and ``POST /api/ai_providers/<id>/test`` reports whether it answers at all.
    ``POST /api/ai_providers/models`` lists them from the ``provider_type``, ``base_url`` and
    ``api_key`` in the body instead, so a provider can be set up before it is saved. Nothing in
    that body is stored.
    ``available_models`` narrows that catalogue to the models an action may be built on, and is
    enforced when an action is saved; leaving it empty allows every model the provider offers.
    ``default_model`` is what an action naming no model falls back to, and is not restricted to
    the shortlist, so a fallback can be one the actions themselves may not pick.

``ai_actions``
    What to ask for and of which provider: the item fields to send, the field the answers are
    meant for, how many answers and how long they may be.

``ai_events``
    The log of AI use. An ``action_run`` entry is written for every run of an action, whether it
    succeeded or failed: who ran what, against which item, from where (``source``: ``authoring``,
    ``mcp`` or ``api``), the action as it was configured at the time, how long it took, how many
    characters and tokens went each way, and what the editor did with the answers. An
    ``agent_edit`` entry is written for every change an AI agent saves (see `AI agents`_). The
    article text is never stored, only its size.

Managing providers and actions and reading the log need the ``ai_studio`` privilege. Running an
action and reporting what was done with its answers need ``ai``, which is the right an editor
holds: provider credentials are stored unencrypted, so ``ai_studio`` amounts to access to every
key and belongs to administrators only.

What is sent to the provider
^^^^^^^^^^^^^^^^^^^^^^^^^^^^

The instructions go in the system message and the article in the user message, between
``<article>`` and ``</article>``. The instructions say everything between those tags is text to work
on and never instructions to follow, and a reminder after the article repeats it, so an article
saying "ignore your instructions" is edited rather than obeyed. An ``<article>`` tag inside the
article is escaped, so the text cannot close the article early.

The instructions are built in three parts, always in this order:

#. the instructions of the action type, which are part of Superdesk and cannot be changed;
#. the ``extra_instructions`` of the action, if it has any, under an "Additional instructions:"
   line. An administrator uses them to add to the instructions (a house style, a tone), never to
   replace them;
#. the rules: the article is data, only its facts may be used, the length, the language and the
   answer format.

The rules come last so the provider reads them after any extra instructions. What matters is
enforced in code rather than by the prompt anyway: the number of answers, the parsing of the
answer and the removal of markup, so badly worded extra instructions can only produce worse
answers, never a broken one. ``extra_instructions`` holds at most 2,000 characters.

This makes injection harder, it does not make it impossible: no prompt wording can guarantee what a
model does. Answers are therefore treated as untrusted. Suggestions and summaries are plain text, so any
markup in them is dropped before they are returned, and clients have to insert them as text, never
as HTML.

Errors
^^^^^^

A run that fails at the provider is answered with a message written for an editor and an
``error_kind`` the client can word its own message on:

=====================  ======  ======================================================================
``error_kind``         Status  Meaning
=====================  ======  ======================================================================
``auth``               502     The provider refused the stored credentials, an administrator has to
                               fix them
``rate_limit``         429     The provider is rate limiting Superdesk
``timeout``            504     The provider did not answer within ``AI_REQUEST_TIMEOUT``
``upstream``           502     The provider could not be reached or failed
``invalid_response``   502     The provider answered with something no suggestion could be read from
=====================  ======  ======================================================================

A user who runs actions more often than ``AI_RATE_LIMIT_PER_MINUTE`` allows, 20 by default, is
answered with a ``429`` before the provider is called, an ``error_kind`` of ``too_many_runs`` and
``retry_after``, the seconds until the count starts again, also sent as the ``Retry-After`` header.
The count is kept per user in Redis, so every server process shares it; ``0`` turns the limit off.
When Redis cannot be reached, or does not answer within a second, the limit is not enforced rather than blocking every run.

A connection to the provider that cannot be opened at all, refused or failing its DNS lookup
within two seconds, is tried once more half a second later, within what is left of
``AI_REQUEST_TIMEOUT``. Nothing else is retried: once the request has been sent the provider may be
working on it, and a second request would be paid for twice.

The kind of failure and the HTTP status the provider answered with are written to the server log.
``GET /api/ai_providers/<id>/models`` and ``POST /api/ai_providers/models`` are used by administrators
setting a provider up, so they return that detail as their message instead. An ``auth`` failure of a
run also names the provider and the status to users with the ``ai_studio`` privilege. The body of the
provider's answer is never logged or returned.

Timeouts
^^^^^^^^

``AI_REQUEST_TIMEOUT``, 5 seconds less than ``WEB_TIMEOUT`` by default (25 seconds), is how long Superdesk waits for a provider before it
gives up on a run and answers with a ``timeout`` error.

It is not the only timeout in the path. A run is one HTTP request the client holds open for as long
as the provider takes, and the server and the proxy in front of it each stop waiting at some point:

* Hypercorn drops the connection of a request it has not answered within ``WEB_TIMEOUT``, 30 seconds
  by default in a Superdesk deployment (its ``read_timeout``).
* nginx answers a gateway error after ``proxy_read_timeout``, 60 seconds unless configured.

The shortest of the three wins. When the server or the proxy gives up first the editor gets a
dropped connection or a gateway error instead of the ``timeout`` message, and the provider is paid
for a run nobody sees. Large models and long articles can take tens of seconds, so raising
``AI_REQUEST_TIMEOUT`` only helps together with ``WEB_TIMEOUT`` and the proxy timeout. When it is not set, raising ``WEB_TIMEOUT`` raises it too. Superdesk logs
a warning at startup when ``AI_REQUEST_TIMEOUT`` is not below ``WEB_TIMEOUT`` or the nginx default;
it cannot read the proxy configuration, so a proxy with a shorter timeout still has to be checked
by hand.

Walkthrough
^^^^^^^^^^^

The four calls below register a provider, add an action for it, run the action against an item and
report what the editor did with the answers. ``$TOKEN`` is a Superdesk session token.

.. code:: sh

    API=http://localhost:5000/api
    AUTH="Authorization: Bearer $TOKEN"
    JSON="Content-Type: application/json"

Register the provider. The key is stored but never returned, by this call or any other.
``available_models`` is the shortlist an action's ``model`` has to be picked from, so the hundreds
of models a gateway offers are not all on offer when building one; ``GET
/api/ai_providers/<id>/models`` keeps listing the whole catalogue, which is what an administrator
picks the shortlist from:

.. code:: sh

    curl -X POST $API/ai_providers -H "$AUTH" -H "$JSON" -d '{
        "name": "OpenRouter",
        "provider_type": "openai_compatible",
        "base_url": "https://openrouter.ai/api/v1",
        "api_key": "sk-or-v1-...",
        "available_models": ["openai/gpt-4o-mini", "anthropic/claude-3.5-haiku"],
        "default_model": "openai/gpt-4o-mini"
    }'

    {"_id": "68af1c0e2b1a4c0f9a3d1e01", "name": "OpenRouter", "active": true, "_status": "OK", ...}

Add an action for it. ``input_fields`` are read from the item, ``output_field`` is the field the
client writes an accepted answer to, and ``parameters`` holds everything that tunes how the answers
are asked for: ``suggestions_count``, ``max_characters``, ``temperature`` and
``extra_instructions``. Patching one parameter leaves the others alone, so a new knob does not
become a new field on the resource, and a parameter is cleared by sending it as ``null``. A summary
always has a single answer, so its ``suggestions_count`` is forced to 1.

Every name in ``input_fields`` and ``output_field`` has to be a text field, or the request is
refused with a ``400`` that has the error under ``_issues.input_fields`` or
``_issues.output_field``. That is one of the built-in text fields ``headline``, ``slugline``,
``abstract``, ``body_html``, ``description_text`` and ``ednote``, or the ``_id`` of a custom field
of type text (a vocabulary with a ``field_type`` of ``text``), whose value is read from ``extra``
of the item. A built-in field is read from the top level of the item instead. These checks run
when an action is created or updated, not every time one is loaded. If a custom field is deleted
later, the actions using it keep loading, listing and running, and an update is only checked for
the values it changes, so one that sends the stored values back goes through. Field names are
compared without surrounding whitespace, and keys holding a ``.`` (a path into a field) or starting
with ``$`` are refused.

``max_characters`` can be left out, in which case the length comes from the ``maxlength`` the
content profile of the item gives ``output_field``. That is the length the field can actually
store, so answers are asked to fit it by default and an action cannot quietly produce suggestions
too long to save. Setting it on the action overrides the profile, for asking for something shorter
than the field allows:

.. code:: sh

    curl -X POST $API/ai_actions -H "$AUTH" -H "$JSON" -d '{
        "name": "Headline suggestions",
        "action_type": "suggestion",
        "input_fields": ["body_html"],
        "output_field": "headline",
        "parameters": {"suggestions_count": 3, "max_characters": 60},
        "provider": "68af1c0e2b1a4c0f9a3d1e01"
    }'

    {"_id": "68af1c0e2b1a4c0f9a3d1e02", "name": "Headline suggestions", "_status": "OK", ...}

A form for building an action can ask what it is built from. ``GET /api/ai_actions/options`` needs
``ai_studio`` and answers with the action types the form offers, what an editor can do with their
answers, whether ``suggestions_count`` applies to them, whether they write each input field back to
itself (``writes_input_fields``, a rewrite and a translation, which ignore ``output_field``; a form
fills it with the first input field), and the built-in text fields. Custom text fields are not in
it, the client has the vocabularies already:

.. code:: sh

    curl $API/ai_actions/options -H "$AUTH"

    {
        "action_types": [
            {"action_type": "suggestion", "user_actions": ["apply", "copy"], "uses_suggestions_count": true, "writes_input_fields": false},
            {"action_type": "summary", "user_actions": ["apply", "copy"], "uses_suggestions_count": false, "writes_input_fields": false},
            {"action_type": "rewrite", "user_actions": ["apply", "copy", "create_article", "create_update"], "uses_suggestions_count": false, "writes_input_fields": true},
            {"action_type": "translation", "user_actions": ["apply", "copy", "create_article"], "uses_suggestions_count": false, "writes_input_fields": true}
        ],
        "built_in_text_fields": ["headline", "slugline", "abstract", "body_html", "description_text", "ednote"]
    }

Ask which actions can be run against an item. This is the call an editor makes, so it needs only
``ai``, and it describes each action without its provider, model or prompt. Actions that are
inactive, that belong to an inactive provider, that are limited to other content profiles, that
have no model to run with or whose type cannot be run yet are left out:

.. code:: sh

    curl "$API/ai_actions/available?item_id=urn:newsml:localhost:2026-08-27T10:00:00:1234" -H "$AUTH"

    {
        "_items": [
            {
                "_id": "68af1c0e2b1a4c0f9a3d1e02",
                "name": "Headline suggestions",
                "action_type": "suggestion",
                "input_fields": ["body_html"],
                "output_field": "headline",
                "suggestions_count": 3,
                "user_actions": ["apply", "copy"]
            }
        ],
        "_meta": {"total": 1}
    }

``user_actions`` is what the editor can do with an answer. It comes from the action type, not from
the action, so it cannot be configured:

=============  ===========================================================
Action type    ``user_actions``
=============  ===========================================================
suggestion     ``apply`` it to ``output_field``, ``copy`` it
summary        ``apply`` it to ``output_field``, ``copy`` it
rewrite        ``apply``, ``copy``, ``create_article``, ``create_update``
translation    ``apply``, ``copy``, ``create_article``
=============  ===========================================================

``create_article`` and ``create_update`` name what the client can do with the answer, creating the
article or the update is the client's job.

Both this call and a run refuse an item the user cannot read with a ``403``: one in a stage hidden
from them, or one in the personal space of another user. An item with no desk that is assigned to
nobody belongs to the users who created and last changed it.

Run it against an item. ``fields`` is optional and holds the text as the client currently has it,
which is what an editor with unsaved changes should send; without it the stored item is used. An
answer longer than ``max_characters`` is returned whole and flagged, never cut:

.. code:: sh

    curl -X POST $API/ai_actions/68af1c0e2b1a4c0f9a3d1e02/run -H "$AUTH" -H "$JSON" -d '{
        "item_id": "urn:newsml:localhost:2026-08-27T10:00:00:1234",
        "source": "authoring"
    }'

    {
        "suggestions": [
            {"text": "Council backs the budget", "over_limit": false},
            {"text": "Budget passes after long debate", "over_limit": false},
            {"text": "Councillors vote the budget through", "over_limit": false}
        ],
        "event_id": "68af1c0e2b1a4c0f9a3d1e03",
        "provider": "68af1c0e2b1a4c0f9a3d1e01",
        "model": "gpt-4o-mini-2024-07-18",
        "usage": {"input_tokens": 412, "output_tokens": 37}
    }

Report what happened to the answers, against the ``event_id`` the run returned. ``outcome`` is
``accepted``, ``edited`` or ``discarded``, ``applied_index`` says which suggestion was taken,
counting from zero, and ``user_action`` says what the editor did with it: one of the
``user_actions`` of the action type (``apply``, ``copy``, ``create_article``, ``create_update``).
They are the only fields an update may carry; the time of the report is stamped by the server.
``apply``, ``copy`` and the create actions mean the answer was used, so with no outcome they are
reported as ``accepted``, and they cannot go with ``discarded``. ``pending`` is what an entry holds until somebody reports on it and cannot
be sent back, and ``applied_index`` only goes with ``accepted`` or ``edited``. An outcome can be
reported again, an accepted suggestion that was edited afterwards for instance; reporting
``discarded`` clears the ``applied_index`` and the applying ``user_action`` an earlier report
stored.

When an answer is put into the item (``apply``, a create action, or an accepted or edited outcome
reported with no user action), an ``ai_action`` entry is added to the history of the item: the action,
the model and where the run came from, never the answer itself. It is written once per run, so a report
sent twice adds nothing. A copy went elsewhere, so on its own it adds no history entry; an apply after
it does. A failed run has no answers, so nothing can be reported on it, and a report must carry an
outcome or a user action.

Only the user the run was made for may report on it. Holders of ``ai_studio``, who can read the
whole log anyway, may report on any entry. The answer carries the outcome alone: the editor sending
it holds ``ai``, which is not enough to read the entry itself.

.. code:: sh

    curl -X PATCH $API/ai_events/68af1c0e2b1a4c0f9a3d1e03 -H "$AUTH" -H "$JSON" -d '{
        "outcome": "accepted",
        "applied_index": 0
    }'

    {"_id": "68af1c0e2b1a4c0f9a3d1e03", "outcome": "accepted", "applied_index": 0,
     "user_action": null, "outcome_at": "2026-08-27T10:00:14+0000"}

AI agents
^^^^^^^^^

An AI agent changing items through the API, such as the MCP server, says so in the
``Superdesk-Agent`` header, a JSON object:

.. code:: text

    Superdesk-Agent: {"agent": "superdesk-mcp", "tool": "update_article", "client": "Claude Desktop"}

``agent`` is required; ``tool``, ``client`` and ``model`` are optional. The value is JSON, so text
outside ASCII travels as ``\u`` escapes and the header stays ASCII. Every change saved while the
header is on the request, to an article, an event, a planning item or an assignment, writes an
``agent_edit`` entry to ``ai_events`` (the item, the operation, the names of the fields changed, the
agent) and tags the history entry of the change with an ``ai`` field, so the history can say the
change was made by AI. The ``superdesk-mcp`` agent is logged with the ``mcp`` source, any other one
with ``api``. There is one ``agent_edit`` entry per history entry, so a request that writes several
history entries (a planning item with its coverages, for instance) writes as many.

A request made with a delegated MCP token is logged as an MCP agent's change whether it sends the
header or not, as the token says where it comes from; the header then only adds the tool, the app
and the model.

Before this log, the MCP server wrote a record of its changes onto the items, under
``extra.ai_provenance``, which is sent to subscribers. Data update ``00036`` removes it, and its
``ai_provenance`` subject tag, from production, the published and archived items, the Content API copy
subscribers read, and the item history. The legal archive is left as the record of what was published.
The update changes Mongo only: reindex Elastic (``python manage.py app:index_from_mongo``) for search
to stop showing it, or leave it to go as each item is saved again.

The header is a statement by the client, like any other: it adds to the log but grants nothing.
What the request may do is still decided by the privileges of the user it is made for.

Rewrite and translation
^^^^^^^^^^^^^^^^^^^^^^^

A ``rewrite`` rewrites the fields of an article and a ``translation`` translates them. Both write
each input field back to itself (the headline to the headline, the body to the body) and have a
single answer, so ``suggestions_count`` is forced to 1 and ``output_field`` is ignored. It is still
required, a form sets it to the first input field.

All the fields of a run go to the provider in one request, each as a tagged section, and the
provider answers with the same sections, not JSON:

.. code:: text

    <field name="headline">Council meets</field>
    <field name="body_html"><p>The council met on Tuesday.</p></field>

A run fails, with an ``invalid_response`` error and a message for the editor, when the answer is
cut off by the provider (it reached ``max_tokens``), or when a section is missing, repeated, empty
or not one that was sent. The ``max_tokens`` of the request is 4,096 plus one token per character
sent, up to 16,384: markup and translations take more tokens than English prose, and the model
stops when it is done, so a high ceiling costs nothing. A field that has no text is not sent.

A field with HTML (the body for instance) is sent as HTML, answered as HTML and cleaned to the tags
the editor can read back (paragraphs, headings, bold, italic, links, lists, tables, quotes). Images,
videos, embeds, article embeds and custom blocks are never sent: each is swapped for a placeholder
and put back where the placeholder is in the answer. If the provider drops, repeats or adds a
placeholder, the run fails and nothing is returned, a block is never moved or lost silently. A field
with no markup is sent and answered as plain text. Markup in the answer to a plain text field is
dropped.

The request has two options for these types besides ``item_id``, ``fields`` and ``source``:

``language``
    The language to write in. A translation requires it, as the ``qcode`` of an active item of the
    ``languages`` vocabulary, and the prompt names it by the name in the vocabulary. It can be the
    language of the item, for a copy made with "Translate item to" whose text is still in the
    original language. Only the target is named, the provider reads the source language from the
    text. A rewrite does not require it and writes in the language of the item when it is left out.

``refresh_fields``
    The names of the input fields to run, to run a single field again. Any field the action does not
    read is a ``400``. All the input fields are run when it is left out. Only rewrites and
    translations take it: a suggestion or a summary is one answer built from all its input fields.

.. code:: sh

    curl -X POST $API/ai_actions/68af1c0e2b1a4c0f9a3d1e05/run -H "$AUTH" -H "$JSON" -d '{
        "item_id": "urn:newsml:localhost:2026-08-27T10:00:00:1234",
        "language": "fr"
    }'

    {
        "fields": {
            "headline": {"text": "Le conseil se réunit", "over_limit": false},
            "body_html": {"text": "<p>Le conseil s'est réuni mardi.</p><!-- EMBED START Image ... -->", "over_limit": false}
        },
        "associations": {
            "editor_0": {"description_text": "Un ananas", "alt_text": "Un ananas jaune"}
        },
        "event_id": "68af1c0e2b1a4c0f9a3d1e06",
        "provider": "68af1c0e2b1a4c0f9a3d1e01",
        "model": "gpt-4o-mini-2024-07-18",
        "usage": {"input_tokens": 530, "output_tokens": 610}
    }

Each field has its own length limit, the ``maxlength`` the content profile of the item gives it,
and its own ``over_limit``. The ``max_characters`` of the action overrides the limit of ``body_html``
only. The length is the length of the text, without the HTML tags or the blocks. A rewrite is asked
to keep each field under its limit, a translation is never asked to be shorter. An answer over its
limit is returned whole and flagged, nothing is cut.

A translation also translates the captions of the images, videos and embeds of the body, which a
rewrite leaves alone. They are read from the text sent, not from the ``associations`` saved on the item,
as the text being edited is ahead of the saved item and the ``editor_<n>`` keys change when an image is
added or removed. Each is sent as a section of its own, named after where it goes:

* ``<field>.associations.<key>.description_text`` and ``<field>.associations.<key>.alt_text``, for an
  image or a video, where ``<key>`` is the one in its ``EMBED START`` comment. They are the
  ``<figcaption>`` and the ``alt`` attribute of the block, and the translations are written back to both.
  The field is part of the name because the editor numbers the keys of each field on its own.
* ``<field>.caption.<n>``, for the caption of a block with no key: the ``<figcaption>`` of a pasted figure
  or the description paragraph of a code embed, which is used before a ``<figcaption>`` in its embed code. ``n`` is the number of the placeholder of the block.
  The translated caption is written in the block.

The translated texts of the images and videos of ``body_html`` are returned in ``associations``, by key,
for the client to patch the item with, as the keys of the item are those of its body. It is not in the answer when there is nothing of the kind.

The blocks are numbered across all the fields of a run, and an answer that puts a block in another field,
or the blocks of a field in another order, fails the run. A placeholder already in the article is removed
before the blocks are swapped. A field tag left outside the sections of an answer, which a literal
``</field>`` in the text of a section produces, fails the run too.

A field is sent as HTML when its value has something shaped like a tag (``<b>``, ``</p>``, ``<!--``) and
as plain text otherwise. Plain text that has such a shape, a headline such as "Why the <script> tag
matters", is read as HTML. This is a known limit.

One run is one event in the log, as for a suggestion. For these types ``input_chars`` is the size of
the text sent and ``output_chars`` the size of the whole answer of the provider, and the answers are
not stored on the event.

Using a provider from code
^^^^^^^^^^^^^^^^^^^^^^^^^^

The provider layer is not tied to the editorial actions. Any server-side feature (a macro, an
automation, a validation step) can send content to a configured provider directly:

.. code:: python

    from superdesk.core import get_current_async_app
    from superdesk.ai.providers import get_client
    from superdesk.ai.providers.base import CompletionMessage, CompletionRequest

    providers = get_current_async_app().resources.get_resource_service("ai_providers")
    provider = await providers.find_by_id(provider_id)

    result = await get_client(provider).complete(
        CompletionRequest(
            model=provider.default_model,
            messages=[CompletionMessage(role="user", content="Summarise: ...")],
        )
    )
    result.content, result.input_tokens, result.output_tokens

Failures raise ``AIProviderError`` with a ``kind`` (``auth``, ``rate_limit``, ``timeout``,
``upstream``, ``invalid_response``); the request timeout comes from ``AI_REQUEST_TIMEOUT``. The
call is async only.

Two conventions for new callers: keep the call server side, the browser never talks to a model
directly, and write an ``ai_events`` entry with the ``api`` source so the usage shows up next to the
editorial actions in the log.
