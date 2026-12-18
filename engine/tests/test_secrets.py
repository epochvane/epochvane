from epochvane.config import EnvSecretResolver, env_name
from epochvane.resources.base import SecretRef


def test_resolves_from_environment():
    ref = SecretRef(name="model-credentials", key="api-key")
    assert env_name(ref) == "MODEL_CREDENTIALS_API_KEY"
    assert EnvSecretResolver({"MODEL_CREDENTIALS_API_KEY": "s"}).resolve(ref) == "s"
    assert EnvSecretResolver({}).resolve(ref) is None
