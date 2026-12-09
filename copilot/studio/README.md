# Copilot Studio connector

- `apiDefinition.swagger.json`: OpenAPI 2.0 definition (Power Platform custom connectors require 2.0).
- `apiProperties.json`: Entra ID OAuth settings for the connector.

Placeholders like `{{API_HOST}}` are filled by `python -m app.package_builder` into `dist/copilot-studio-connector/`.
Import steps, agent instructions and publishing: **DEPLOY.md section 7**.
