package redact

import "testing"

func TestTextCredentialCorpus(t *testing.T) {
	for _, tc := range []struct{ input, want string }{
		{`"api_key": "secret-value"`, `"api_key": "[REDACTED]"`},
		{`AWS_SECRET_ACCESS_KEY=hidden`, `AWS_SECRET_ACCESS_KEY=[REDACTED]`},
		{`Authorization: Bearer abc123.secret`, `Authorization: Bearer [REDACTED]`},
		{"api_key\u00a0=\u00a0hidden", "api_key\u00a0=\u00a0[REDACTED]"},
		{"Bearer\u00a0abcdefgh-!", "Bearer [REDACTED]!"},
		{`éBearer abcdefgh-Bearer abcdefgh`, `éBearer abcdefgh-Bearer [REDACTED]`},
		{"-----BEGIN RSA PRIVATE KEY-----\nsecret\n-----END RSA PRIVATE KEY-----", "[REDACTED PRIVATE KEY]"},
		{`ghp_abc123`, `[REDACTED]`},
		{`sk-abc_123- `, `[REDACTED]- `},
		{`xoxb-team-secret- `, `[REDACTED]- `},
		{`sk-abc-é`, `[REDACTED]é`},
		{`ghp_abc-é`, `[REDACTED]-é`},
		{`!sk-abc_123-?`, `![REDACTED]-?`},
		{`(xoxr-team-service---).`, `([REDACTED]---).`},
		{`éxoxb-foo-sk-secret`, `éxoxb-foo-[REDACTED]`},
		{`xoxb-team-secret`, `[REDACTED]`},
		{`sk-abc_123`, `[REDACTED]`},
		{`eyJheader.payload.signature`, `[REDACTED_JWT]`},
		{`eyJheader.payload.sig-- `, `[REDACTED_JWT]-- `},
		{`ordinary words stay visible`, `ordinary words stay visible`},
		{`éghp_secret ghp_tokené !ghp_safe!`, `éghp_secret ghp_tokené ![REDACTED]!`},
	} {
		if got := Text(tc.input); got != tc.want {
			t.Errorf("Text(%q)=%q, want %q", tc.input, got, tc.want)
		}
	}
}
