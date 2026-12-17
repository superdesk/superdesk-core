Authentication Server
=====================

Superdesk provides an OAuth2 authentication server for the `production API`_. The server is
using the `Client Credentials Grant`_ with JWT access token.

The endpoint used in Superdesk is ``/api/auth_server/token``.

.. _Client Credentials Grant: https://tools.ietf.org/html/rfc6749#section-4.4
.. _production API: production_api.html

Overview
--------

Here is the sequence of the authentication, which must entirely be done in HTTPS:

.. uml::

    title Authentication server flow in Superdesk (for third party clients)

    boundary client
    control "authentication server" as auth_server
    boundary "resource server\n(//Production API//)" as res_server

    client -> auth_server: request token
    note right
        using **client credentials** grant
        and **HTTP Basic Authentication**
    end note

    alt <color: green>success</color>
        client <- auth_server : **JWT** access token
        note right
            JWT payload contains the **client id**,
            the **expiration date**, and the **scope**
        end note
        loop
            client -> res_server: request with access token
            res_server -> res_server: validate **JWT** token signature, \nclient_id, expiration date and scope
            alt <color:green>valid token</color>
                client <- res_server: request answer
            else <color:DarkRed>invalid token (bad signature, expired token)</color>
                client <- res_server: HTTP 401 (Unauthorized) error
            else <color:DarkRed>invalid scope</color>
                client <- res_server: HTTP 403 (Forbidden) error
            end
        end

    else <color:DarkRed>failure</color>
        auth_server -> client: HTTP error\n(400 or something else)
        note right
            a //JSON// payload with ""error"" key should be present,
            the value being an explanation of the issue
        end note

    end

Settings
--------

The variables explained in the table below can be set, either as environment variable or
in ``settings.py``.

Please note that for ``AUTH_SERVER_SHARED_SECRET`` we recommend to use environment
variable instead of settings to limit attack surface if a malicious user gains access to
your settings.


============================  ========================================================
name                          explanation
============================  ========================================================
AUTH_SERVER_EXPIRATION_DELAY  delay in seconds when the access token is valid,
                              after this delay, a new token is needed.
                              Default to 86400 (1 day)
AUTH_SERVER_SHARED_SECRET     a secret shared with resource server to sign/validate
                              the access token. We recommend to set this value using
                              environment variable.
============================  ========================================================

Allowing a client
-----------------

A client needs to be registered with Superdesk authentication server.

You need to specify a *client id*, a *password* and the *scopes* allowed (see below).

This is done using ``python manage.py auth_server:register_client``, please check the
appropriate documentation in :ref:`cli` section.

Delegated MCP integrations are registered separately from Production API clients using
``--mcp-redirect-uri``. The URI is matched exactly and must use HTTPS, except for loopback
development. Register the allowed delegated scopes with ``--scope`` (repeatable); MCP clients default
to ``superdesk:read`` if none is supplied. These clients cannot use the Production API client-credentials
grant. Their browser authorization flow is opt-in. The token server also exposes
``/api/auth_server/revoke`` for these clients:
authenticate with HTTP Basic and POST the ``token`` form parameter. Revoking either the
access or refresh token revokes the associated grant.
The MCP server supplies the requesting app's self-reported name and redirect address over an
authenticated backchannel, bound to the authorization request. Both are shown on the consent
screen; the app name is not independently verified. Core and MCP must both support this
backchannel when deploying the delegated browser flow.

An experimental Superdesk-hosted username/password login and consent screen is available
behind ``AUTH_SERVER_DELEGATED_BROWSER_ENABLED = True``. It requires a configured
``auth_db`` service, Redis, HTTPS and a strong, shared ``SECRET_KEY``. Redis failure blocks
login. Configure trusted proxy addressing and rate limits appropriately for the deployment.
When the SAML module is enabled, the login page also offers SAML single sign-on. Delegated SAML
login requires strict SAML validation and an IdP response correlated to the issued request.
``AUTH_SERVER_DELEGATED_SAML_FORCE_AUTHN`` defaults to ``True`` and requests fresh authentication
from the identity provider for delegated SAML logins. Set it to ``False`` to disable the request.
This does not change ordinary Superdesk SAML login; the identity provider determines how to satisfy
the request.
Delegated access remains experimental and must not be enabled for production. The supported scopes are
``superdesk:read`` (read operations), ``superdesk:write`` (editorial changes), and
``superdesk:publish`` (publication and withdrawal). Only explicitly classified API operations are
available; unclassified endpoints are denied. Some operations that may run macros or routing rules require
both write and publish, including planning and event changes that may post updates. Existing user privileges
still apply. Editing a scheduled item is a write operation, but including ``publish_schedule`` in an
archive item update also requires publish because it can withdraw a scheduled publication;
content-list changes can affect live displays and AI actions can send content to external services.
An integration's requested scopes must be a subset of its registered scopes, and are bound to the grant
until reauthorization. The consent screen shows only the requested scopes, not all scopes registered
for the client. The MCP server must also be configured to request the desired scopes; registering
``superdesk:write`` alone does not grant it.
Delegated access cannot create editorial, resource, or SAMS asset locks because it does not have
a normal Superdesk session whose termination would release them.
Ingest-provider, subscriber and publish-queue reads are not delegated because their responses can
contain connection configuration or credentials. Tools that depend on those reads are unavailable.
For authenticated requests, ``g.get("mcp", False)`` indicates whether the request uses a
delegated MCP token. Core request handlers can also use ``request.storage.request.get("mcp", False)``.


Delegated MCP follow-up
-----------------------

- [ ] Allow desk-filtered ``list_users`` with ``superdesk:read``, subject to existing user permissions.
- [ ] Provide server-side sanitized ingest-provider, subscriber and publish-queue reads under
  ``superdesk:read``. Do not rely on client-supplied projections to hide credentials or connection
  details. Enable the dependent ingest, distribution and queue tools and test that sensitive fields
  cannot be retrieved.
- [ ] Enable ``add_rss_source`` using the sanitized ingest-provider read and the existing write and
  publish scope checks, while preserving user permissions and validating the creation request.
- [ ] Support grant-aware editorial and planning locks, with reliable cleanup on revocation and expiry.
  Enable ``lock_item``, ``unlock_item`` and the lock-dependent event and planning actions. Require write
  for locks and preserve the existing write and publish requirements for planning actions; test ownership,
  cleanup and failed or interrupted operations.


Scope
-----

To interact with the production API, clients need to be explicitly allowed to perform
actions. This is done using the ``--scope`` argument when registering the client. The
possible values are:

================    ======================================================
permission          explanation
================    ======================================================
ARCHIVE_READ        The client can read items from archive collection
DESKS_READ          The client can get desks metadata
PLANNING_READ       The client can retrieve planning items
CONTACTS_READ       The client can get contacts metadata
USERS_READ          The client can retrieve users
ASSIGNMENTS_READ    The client can retrieve assignments
EVENTS_READ         The client can retrieve events
CONTENT_LISTS_READ  The client can retrieve content lists and their items
================    ======================================================

Access token
------------

If client is allowed, an access token is generated and can be used to access the desired
resources. The token is a `JSON Web Token`_ (JWT), which is signed, allowing the resource
server to verify it.

The payload of the token will contain the following keys:

=========  ====================================================================
key        explanation
=========  ====================================================================
client_id  id of the allowed client
iss        principal that issued the JWT, it's always ``Superdesk Auth Server``
iat        time when the JWT was issued (Unix time)
exp        expiration time (Unix time)
scope      list of allowed scopes (see above)
=========  ====================================================================

.. _JSON Web Token: https://tools.ietf.org/html/rfc7519

Security
--------

**All the traffic must be encrypted using HTTPS**.

The initial request is done by the client using `HTTP Basic Authentication`_, meaning the
password is going on the wire.

A salted hash of the client *password* is stored in superdesk, along with *client id* and
*scope*.

The JWT access token is not stored, it is only validated by resource server by checking its
signature.

The authorisation server and the resource server share a secret to sign and validate the
JWT Token. We recommend to use an environment variable instead of `settings.py` to set
this secret (the name of the variable is ``AUTH_SERVER_SHARED_SECRET``).

.. _HTTP Basic Authentication: https://tools.ietf.org/html/rfc7617

Testing
-------

By default, unsecured HTTP requests will be rejected. If you want to test authorisation
server with a local instance without HTTPS, you may set the ``AUTHLIB_INSECURE_TRANSPORT``
environment variable in the shell where server is started::

  $ export AUTHLIB_INSECURE_TRANSPORT=1

This is only for testing/development, **do NOT do that in production**.

To test locally a client token request, you can use curl:

.. code:: sh

    #!/bin/sh

    CLIENT_ID=0102030405060708090a0b0c
    CLIENT_SECRET=789101112
    URL=http://127.0.0.1:5000/api/auth_server/token

    curl -u ${CLIENT_ID}:${CLIENT_SECRET} -XPOST ${URL} -F grant_type=client_credentials

You can check Authlib_ documentation for more informations.

.. _Authlib: https://docs.authlib.org

CLI
---

You can manage tokens using Superdesk's CLI. Check ``auth_server:*`` commands at
:ref:`cli` for details.
