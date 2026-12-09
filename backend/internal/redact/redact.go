// Package redact masks common credential shapes before they leave the Go worker.
package redact

import (
	"regexp"
	"strings"
	"unicode"
	"unicode/utf8"
)

var (
	whitespace    = `\t-\r\x1c-\x20\x{0085}\p{Z}`
	authorization = regexp.MustCompile(`(?i)(authorization[` + whitespace + `]*[:=][` + whitespace + `]*bearer[` + whitespace + `]+)[^` + whitespace + `,;"']+`)
	secretPair    = regexp.MustCompile(`(?i)(["']?(?:access[_-]?token|refresh[_-]?token|api[_-]?key|client[_-]?secret|secret[_-]?key|private[_-]?key|aws[_-]?secret[_-]?access[_-]?key|password|passwd|credential|token|secret)["']?[` + whitespace + `]*[:=][` + whitespace + `]*["']?)[^` + whitespace + `,;"']+`)
	bearer        = regexp.MustCompile(`(?i)Bearer[` + whitespace + `]+[A-Za-z0-9._~+/=-]{8,}`)
	privateKey    = regexp.MustCompile(`-----BEGIN [A-Z ]*PRIVATE KEY-----(?s:.*?)-----END [A-Z ]*PRIVATE KEY-----`)
	token         = regexp.MustCompile(`(?:gh[opurs]_[A-Za-z0-9_]+|xox[baprs]-[A-Za-z0-9-]+|sk-[A-Za-z0-9_-]+)`)
	tokenWhole    = regexp.MustCompile(`^(?:gh[opurs]_[A-Za-z0-9_]+|xox[baprs]-[A-Za-z0-9-]+|sk-[A-Za-z0-9_-]+)$`)
	jwt           = regexp.MustCompile(`eyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+`)
	jwtWhole      = regexp.MustCompile(`^eyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+$`)
)

// Text preserves the prefixes of key/value pairs and masks common token forms.
func Text(value string) string {
	value = authorization.ReplaceAllString(value, `${1}[REDACTED]`)
	value = secretPair.ReplaceAllString(value, `${1}[REDACTED]`)
	value = replaceLeadingBoundaryMatches(value, bearer, "Bearer [REDACTED]")
	value = privateKey.ReplaceAllString(value, "[REDACTED PRIVATE KEY]")
	value = replaceWordMatches(value, token, tokenWhole, "[REDACTED]")
	return replaceWordMatches(value, jwt, jwtWhole, "[REDACTED_JWT]")
}

func replaceWordMatches(value string, pattern, whole *regexp.Regexp, replacement string) string {
	var out strings.Builder
	search, last := 0, 0
	for search < len(value) {
		match := pattern.FindStringIndex(value[search:])
		if match == nil {
			break
		}
		start, end := search+match[0], search+match[1]
		if !wordBoundary(value, start) {
			search = start + 1
			continue
		}
		for end > start && (!wordBoundary(value, end) || !whole.MatchString(value[start:end])) {
			end--
		}
		if end == start {
			search = start + 1
			continue
		}
		out.WriteString(value[last:start])
		out.WriteString(replacement)
		last = end
		search = end
	}
	if last == 0 {
		return value
	}
	out.WriteString(value[last:])
	return out.String()
}

func replaceLeadingBoundaryMatches(value string, pattern *regexp.Regexp, replacement string) string {
	var out strings.Builder
	search, last := 0, 0
	for search < len(value) {
		match := pattern.FindStringIndex(value[search:])
		if match == nil {
			break
		}
		start, end := search+match[0], search+match[1]
		if !wordBoundary(value, start) {
			search = start + 1
			continue
		}
		out.WriteString(value[last:start])
		out.WriteString(replacement)
		last = end
		search = end
	}
	if last == 0 {
		return value
	}
	out.WriteString(value[last:])
	return out.String()
}

func wordBoundary(value string, index int) bool {
	left, right := false, false
	if index > 0 {
		r, _ := utf8.DecodeLastRuneInString(value[:index])
		left = wordRune(r)
	}
	if index < len(value) {
		r, _ := utf8.DecodeRuneInString(value[index:])
		right = wordRune(r)
	}
	return left != right
}

func wordRune(r rune) bool { return r == '_' || unicode.IsLetter(r) || unicode.IsNumber(r) }
