Feature: AI events

    @auth
    Scenario: A run writes an event describing it, without a copy of the article
        Given a mocked AI provider at "https://provider.test/v1"
        And an archive item "article-1" with data
        """
        {"profile": "story", "language": "en", "body_html": "<p>The council met on Tuesday.</p>"}
        """
        When we post to "/ai_providers"
        """
        {
            "name": "OpenRouter",
            "provider_type": "openai_compatible",
            "base_url": "https://provider.test/v1",
            "api_key": "secret-key",
            "default_model": "openai/gpt-4o-mini"
        }
        """
        Then we get OK response
        When we post to "/ai_actions"
        """
        {
            "name": "Headline suggestions",
            "action_type": "suggestion",
            "input_fields": ["body_html"],
            "output_field": "headline",
            "parameters": {"max_characters": 60},
            "provider": "#ai_providers._id#"
        }
        """
        Then we get OK response
        When we run the AI action at "/ai_actions/#ai_actions._id#/run"
        """
        {"item_id": "article-1", "source": "authoring"}
        """
        Then we get OK response
        When we get "/ai_events"
        Then we get list with 1 items
        And we get existing resource
        """
        {"_items": [{
            "item_id": "article-1",
            "action_id": "#ai_actions._id#",
            "action_type": "suggestion",
            "provider_id": "#ai_providers._id#",
            "provider_type": "openai_compatible",
            "model_requested": "openai/gpt-4o-mini",
            "model_reported": "openai/gpt-4o-mini",
            "content_profile": "story",
            "language": "en",
            "source": "authoring",
            "status": "ok",
            "input_tokens": 42,
            "output_tokens": 7,
            "suggestions": ["Council votes on budget", "Council backs the budget", "Budget passes at the council"],
            "outcome": "pending"
        }]}
        """
        And we get "body_html" does not exist
        And we get "api_key" does not exist

    @auth
    Scenario: The user a run was made for reports what was done with its answers
        Given a mocked AI provider at "https://provider.test/v1"
        And an archive item "article-1" with data
        """
        {"profile": "story", "language": "en", "body_html": "<p>The council met on Tuesday.</p>"}
        """
        When we post to "/ai_providers"
        """
        {
            "name": "OpenRouter",
            "provider_type": "openai_compatible",
            "base_url": "https://provider.test/v1",
            "default_model": "openai/gpt-4o-mini"
        }
        """
        Then we get OK response
        When we post to "/ai_actions"
        """
        {
            "name": "Headline suggestions",
            "action_type": "suggestion",
            "input_fields": ["body_html"],
            "output_field": "headline",
            "provider": "#ai_providers._id#"
        }
        """
        Then we get OK response
        When we login as user "ai_editor" with password "editor123" and user type "user"
        """
        {"privileges": {"ai": 1}}
        """
        And we run the AI action at "/ai_actions/#ai_actions._id#/run"
        """
        {"item_id": "article-1"}
        """
        Then we get OK response
        And we store response as "ai_run"
        When we patch "/ai_events/#ai_run.event_id#" without an etag
        """
        {"outcome": "accepted", "applied_index": 1}
        """
        Then we get response code 200
        And we get existing resource
        """
        {"_id": "#ai_run.event_id#", "outcome": "accepted", "applied_index": 1, "outcome_at": "__any_value__"}
        """
        And we get "status" does not exist
        And we get "suggestions" does not exist

    @auth
    Scenario: Reporting an outcome on a run made for somebody else is refused
        Given a mocked AI provider at "https://provider.test/v1"
        And an archive item "article-1" with data
        """
        {"profile": "story", "language": "en", "body_html": "<p>The council met on Tuesday.</p>"}
        """
        When we post to "/ai_providers"
        """
        {
            "name": "OpenRouter",
            "provider_type": "openai_compatible",
            "base_url": "https://provider.test/v1",
            "default_model": "openai/gpt-4o-mini"
        }
        """
        Then we get OK response
        When we post to "/ai_actions"
        """
        {
            "name": "Headline suggestions",
            "action_type": "suggestion",
            "input_fields": ["body_html"],
            "output_field": "headline",
            "provider": "#ai_providers._id#"
        }
        """
        Then we get OK response
        When we login as user "ai_editor" with password "editor123" and user type "user"
        """
        {"privileges": {"ai": 1}}
        """
        And we run the AI action at "/ai_actions/#ai_actions._id#/run"
        """
        {"item_id": "article-1"}
        """
        Then we get OK response
        And we store response as "ai_run"
        When we login as user "other_ai_editor" with password "editor123" and user type "user"
        """
        {"privileges": {"ai": 1}}
        """
        And we patch "/ai_events/#ai_run.event_id#" without an etag
        """
        {"outcome": "accepted"}
        """
        Then we get error 403

    @auth
    Scenario: Reading the run log needs the ai_studio privilege
        Given a mocked AI provider at "https://provider.test/v1"
        And an archive item "article-1" with data
        """
        {"profile": "story", "language": "en", "body_html": "<p>The council met on Tuesday.</p>"}
        """
        When we post to "/ai_providers"
        """
        {
            "name": "OpenRouter",
            "provider_type": "openai_compatible",
            "base_url": "https://provider.test/v1",
            "default_model": "openai/gpt-4o-mini"
        }
        """
        Then we get OK response
        When we post to "/ai_actions"
        """
        {
            "name": "Headline suggestions",
            "action_type": "suggestion",
            "input_fields": ["body_html"],
            "output_field": "headline",
            "provider": "#ai_providers._id#"
        }
        """
        Then we get OK response
        When we login as user "ai_editor" with password "editor123" and user type "user"
        """
        {"privileges": {"ai": 1}}
        """
        And we run the AI action at "/ai_actions/#ai_actions._id#/run"
        """
        {"item_id": "article-1"}
        """
        Then we get OK response
        And we store response as "ai_run"
        When we get "/ai_events"
        Then we get error 403
        When we get "/ai_events/#ai_run.event_id#"
        Then we get error 403
        When we setup test user
        And we get "/ai_events"
        Then we get list with 1 items
        When we get "/ai_events/#ai_run.event_id#"
        Then we get OK response
        """
        {"item_id": "article-1", "outcome": "pending"}
        """

    @auth
    Scenario: An item changed by an AI agent is logged and tagged in its history
        Given "desks"
        """
        [{"name": "Sports"}]
        """
        And "archive"
        """
        [{"type": "text", "headline": "test1", "guid": "123", "state": "submitted", "profile": "story",
          "task": {"desk": "#desks._id#", "stage": "#desks.incoming_stage#", "user": "#CONTEXT_USER_ID#"}}]
        """
        And requests are made by the AI agent "superdesk-mcp" with tool "update_article"
        When we patch given
        """
        {"headline": "test2"}
        """
        Then we get OK response
        When we get "/archive_history?where=item_id==%22123%22"
        Then we get list with 2 items
        """
        {"_items": [
          {"version": 1, "operation": "create"},
          {"version": 2, "operation": "update", "ai": {
            "kind": "agent_edit", "source": "mcp", "agent": "superdesk-mcp", "tool": "update_article",
            "client": "Behave", "model": "test-model", "event_id": "__any_value__"
          }}
        ]}
        """
        When we get "/ai_events"
        Then we get list with 1 items
        """
        {"_items": [{
            "kind": "agent_edit",
            "item_type": "archive",
            "item_id": "123",
            "operation": "update",
            "item_fields": ["headline"],
            "source": "mcp",
            "agent": "superdesk-mcp",
            "tool": "update_article",
            "agent_model": "test-model",
            "client": "Behave",
            "desk_id": "#desks._id#"
        }]}
        """
        And we get "headline" does not exist

    @auth
    Scenario: An applied answer is noted in the item history
        Given a mocked AI provider at "https://provider.test/v1"
        And an archive item "article-1" with data
        """
        {"profile": "story", "language": "en", "body_html": "<p>The council met on Tuesday.</p>"}
        """
        When we post to "/ai_providers"
        """
        {
            "name": "OpenRouter",
            "provider_type": "openai_compatible",
            "base_url": "https://provider.test/v1",
            "default_model": "openai/gpt-4o-mini"
        }
        """
        Then we get OK response
        When we post to "/ai_actions"
        """
        {
            "name": "Headline suggestions",
            "action_type": "suggestion",
            "input_fields": ["body_html"],
            "output_field": "headline",
            "provider": "#ai_providers._id#"
        }
        """
        Then we get OK response
        When we run the AI action at "/ai_actions/#ai_actions._id#/run"
        """
        {"item_id": "article-1", "source": "authoring"}
        """
        Then we get OK response
        And we store response as "ai_run"
        When we patch "/ai_events/#ai_run.event_id#" without an etag
        """
        {"user_action": "apply", "applied_index": 0}
        """
        Then we get response code 200
        And we get existing resource
        """
        {"_id": "#ai_run.event_id#", "outcome": "accepted", "applied_index": 0, "user_action": "apply"}
        """
        When we get "/archive_history?where=item_id==%22article-1%22"
        Then we get list with 1 items
        """
        {"_items": [{"operation": "ai_action", "ai": {
            "kind": "action_run",
            "source": "authoring",
            "event_id": "#ai_run.event_id#",
            "action_name": "Headline suggestions",
            "action_type": "suggestion",
            "outcome": "accepted",
            "user_action": "apply",
            "fields": ["headline"]
        }}]}
        """
        When we get "/ai_events/#ai_run.event_id#"
        Then we get existing resource
        """
        {"kind": "action_run", "action_name": "Headline suggestions", "item_fields": ["headline"]}
        """

    @auth
    Scenario: A copied answer is stored as used without noting the item history
        Given a mocked AI provider at "https://provider.test/v1"
        And an archive item "article-1" with data
        """
        {"profile": "story", "language": "en", "body_html": "<p>The council met on Tuesday.</p>"}
        """
        When we post to "/ai_providers"
        """
        {
            "name": "OpenRouter",
            "provider_type": "openai_compatible",
            "base_url": "https://provider.test/v1",
            "default_model": "openai/gpt-4o-mini"
        }
        """
        Then we get OK response
        When we post to "/ai_actions"
        """
        {
            "name": "Headline suggestions",
            "action_type": "suggestion",
            "input_fields": ["body_html"],
            "output_field": "headline",
            "provider": "#ai_providers._id#"
        }
        """
        Then we get OK response
        When we run the AI action at "/ai_actions/#ai_actions._id#/run"
        """
        {"item_id": "article-1"}
        """
        Then we get OK response
        And we store response as "ai_run"
        When we patch "/ai_events/#ai_run.event_id#" without an etag
        """
        {"user_action": "copy"}
        """
        Then we get response code 200
        And we get existing resource
        """
        {"outcome": "accepted", "user_action": "copy"}
        """
        When we get "/archive_history?where=item_id==%22article-1%22"
        Then we get list with 0 items
