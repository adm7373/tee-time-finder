resource "aws_cognito_user_pool" "main" {
  name = "${var.project_name}-users"

  username_attributes      = ["email"]
  auto_verified_attributes = ["email"]

  verification_message_template {
    default_email_option = "CONFIRM_WITH_CODE"
    email_subject        = "Tee Time Finder verification code"
    email_message        = <<-EOT
      Your Tee Time Finder verification code is {####}.

      This message is sent from no-reply@verificationemail.com. If you don't see it
      in your inbox, please check your spam or junk folder.
    EOT
  }

  password_policy {
    minimum_length                   = 12
    require_lowercase                = true
    require_numbers                  = true
    require_symbols                  = true
    require_uppercase                = true
    temporary_password_validity_days = 7
  }
}

resource "aws_cognito_user_pool_client" "web" {
  name         = "${var.project_name}-web"
  user_pool_id = aws_cognito_user_pool.main.id

  generate_secret = false

  allowed_oauth_flows_user_pool_client = true
  allowed_oauth_flows                  = ["code"]
  # `aws.cognito.signin.user.admin` is required for `cognito:groups` to appear
  # in the access token; without it the admin check in app/admin.py never passes.
  allowed_oauth_scopes         = ["openid", "email", "aws.cognito.signin.user.admin"]
  supported_identity_providers = ["COGNITO"]
  # Must match the redirect URI the Lambda sends to /oauth2/token exactly, or
  # Cognito answers with error=redirect_mismatch. Both sides read the same
  # local, defined in lambda.tf, so they cannot drift apart.
  callback_urls = local.cognito_callback_urls
  logout_urls   = local.cognito_callback_urls

  explicit_auth_flows = [
    "ALLOW_USER_SRP_AUTH",
    "ALLOW_USER_PASSWORD_AUTH",
    "ALLOW_REFRESH_TOKEN_AUTH",
  ]
}

resource "aws_cognito_user_pool_domain" "main" {
  domain       = "tee-time-finder-${data.aws_caller_identity.current.account_id}"
  user_pool_id = aws_cognito_user_pool.main.id
}

# Admin group. Membership, not the endpoint, is the permission: the admin routes
# in app/admin.py check for this group in the access token's `cognito:groups`.
# Creating the group here and adding users out of band keeps the Terraform state
# free of personal account information.
resource "aws_cognito_user_group" "admins" {
  name         = "admins"
  user_pool_id = aws_cognito_user_pool.main.id
  description  = "Can trigger the discovery and fingerprint workers from the admin page"
}
