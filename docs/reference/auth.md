# Auth

Import these from `bast.auth` (the `auth` feature).

::: bast.auth.models.ApiKey

::: bast.auth.actions.AssignRole

::: bast.auth.request.AuthStep

::: bast.auth.credentials.BUILTIN_CREDENTIALS

::: bast.auth.verification.ChangeEmail

::: bast.auth.verification.ConfirmEmail

::: bast.auth.models.EmailVerification

::: bast.auth.policies.is_verified

::: bast.auth.actions.CreateApiKey

::: bast.auth.credentials.Credential

::: bast.auth.credentials.CredentialStep

::: bast.auth.credentials.credential_refusal

::: bast.auth.actions.ListApiKeys

::: bast.auth.actions.Login

::: bast.auth.actions.Logout

::: bast.auth.models.PasswordReset

::: bast.auth.actions.Refresh

::: bast.auth.models.RefreshToken

::: bast.auth.actions.Register

::: bast.auth.actions.RegisterWithoutOrganizations

::: bast.auth.actions.RequestPasswordReset

::: bast.auth.verification.RequestEmailVerification

::: bast.auth.actions.ResetPassword

::: bast.auth.actions.RevokeApiKey

::: bast.auth.actions.RotateApiKey

::: bast.auth.models.User

::: bast.auth.models.UserRole

::: bast.auth.tokens.decode_access_token

::: bast.auth.passwords.hash_password

::: bast.auth.tokens.hash_token

::: bast.auth.tokens.issue_access_token

::: bast.auth.tokens.new_api_key

::: bast.auth.tokens.new_opaque_token

::: bast.auth.tokens.parse_api_key

::: bast.auth.request.resolve_request

::: bast.auth.passwords.verify_password

### Password policy

::: bast.auth.password_policy.check_new_password

::: bast.auth.password_policy.MinimumLength

::: bast.auth.password_policy.MaximumLength

::: bast.auth.password_policy.UserAttributeSimilarity

::: bast.auth.password_policy.CommonPassword

::: bast.auth.password_policy.NumericPassword

::: bast.auth.password_policy.PasswordValidator

## Constants

- `MANAGER_ROLES` = `('owner', 'admin')`
- `Headers` = `collections.abc.Mapping[str, str] | collections.abc.Iterable[tuple[str, str]]`
