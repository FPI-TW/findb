"""Historical requests keep independent transactional deployment identities."""

from pathlib import Path


def test_historical_workers_use_same_transaction_as_profile_workers():
    root = Path(__file__).resolve().parents[2]
    helper = (root / "infra/deploy/runtime-secrets/release_fetcher_provider.sh").read_text()
    coordinator = (root / "infra/deploy/runtime-secrets/deploy_fetcher_aws.sh").read_text()
    # The one apply install loop registers every consumer of a provider, then releases
    # each historical consumer under its own stable identity and command.
    loop = coordinator[coordinator.index('while IFS= read -r name; do stables+=("$name")') :]
    assert '< <(provider_historical_names "$provider")' in loop
    assert 'register_provider "$stable" "${stable}-previous"' in loop
    assert 'stable="findb-${profile//_/-}-$provider"' in loop
    assert 'command=(findb-fetch-historical-backfill --provider "${provider//-/_}")' in loop
    assert "historical:findb-fetch-historical-backfill" in helper
    assert "--label com.findb.fetcher.historical-shutdown=date-boundary-v1" in helper
    assert 'docker run -d --name "$historical_name"' not in helper
