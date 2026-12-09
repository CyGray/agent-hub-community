package codemode

import (
	"fmt"
	"net/http"
	"sort"
	"strings"

	"agent-hub/internal/tools"
)

func (e *Engine) Search(args map[string]any, _ tools.Identity) (map[string]any, error) {
	if args["names"] != nil {
		return e.getSchemas(args)
	}
	query := strings.ToLower(strings.TrimSpace(strArg(args["query"])))
	category := strings.ToLower(strings.TrimSpace(strArg(args["category"])))

	var hasRO, wantRO bool
	if rawRO, exists := args["read_only"]; exists && rawRO != nil {
		b, ok := rawRO.(bool)
		if !ok {
			return nil, &CodeModeError{Message: "read_only must be a boolean", Status: http.StatusBadRequest}
		}
		hasRO, wantRO = true, b
	}

	includeSchemas := false
	if rawInc, exists := args["include_schemas"]; exists && rawInc != nil {
		b, ok := rawInc.(bool)
		if !ok {
			return nil, &CodeModeError{Message: "include_schemas must be a boolean", Status: http.StatusBadRequest}
		}
		includeSchemas = b
	}

	defLimit := 20
	maxLimit := 100
	if includeSchemas {
		defLimit = 10
		maxLimit = 10
	}
	limit, err := parseBoundInt(args["limit"], defLimit, 1, maxLimit, "limit")
	if err != nil {
		return nil, err
	}
	offset, err := parseBoundInt(args["offset"], 0, 0, 10000, "offset")
	if err != nil {
		return nil, err
	}

	defs := e.exec.EnabledDefinitions()
	tokens := strings.Fields(query)
	categories := make(map[string]int)

	type scored struct {
		rank  int
		index int
		entry map[string]any
	}
	var ranked []scored

	for idx, tool := range defs {
		cat := strings.ToLower(tool.Category)
		if cat == "" {
			cat = "other"
		}
		categories[cat]++
		strictRO := tools.IsStrictlyReadOnly(tool)
		if category != "" && cat != category {
			continue
		}
		if hasRO && wantRO != strictRO {
			continue
		}
		props, _ := tool.InputSchema["properties"].(map[string]any)
		var paramNames []string
		for k := range props {
			paramNames = append(paramNames, strings.ToLower(k))
		}
		paramStr := strings.Join(paramNames, " ")
		nameLow := strings.ToLower(tool.Name)
		descLow := strings.ToLower(tool.Description)
		haystack := nameLow + " " + cat + " " + descLow + " " + paramStr
		rank := 3
		if len(tokens) > 0 {
			matched := true
			for _, tok := range tokens {
				if !strings.Contains(haystack, tok) {
					matched = false
					break
				}
			}
			if !matched {
				continue
			}
			allInName := true
			allInMeta := true
			metaHay := nameLow + " " + cat + " " + paramStr
			for _, tok := range tokens {
				if !strings.Contains(nameLow, tok) {
					allInName = false
				}
				if !strings.Contains(metaHay, tok) {
					allInMeta = false
				}
			}
			switch {
			case query == nameLow:
				rank = 0
			case allInName:
				rank = 1
			case allInMeta:
				rank = 2
			default:
				rank = 3
			}
		}

		roHint, _ := tool.Annotations["readOnlyHint"].(bool)
		destrHint, _ := tool.Annotations["destructiveHint"].(bool)
		reqList := tool.InputSchema["required"]
		if reqList == nil {
			reqList = []string{}
		}
		entry := map[string]any{
			"name":           tool.Name,
			"category":       cat,
			"read_only":      roHint,
			"destructive":    destrHint,
			"execution_tool": tools.ExecutionToolLabel(tool),
			"scopes":         tool.Scopes,
			"required":       reqList,
			"summary":        tools.FirstSentence(tool.Description),
		}
		if includeSchemas {
			idemHint, _ := tool.Annotations["idempotentHint"].(bool)
			owHint, _ := tool.Annotations["openWorldHint"].(bool)
			entry["description"] = tool.Description
			entry["inputSchema"] = tool.InputSchema
			entry["idempotent"] = idemHint
			entry["open_world"] = owHint
		}
		ranked = append(ranked, scored{rank: rank, index: idx, entry: entry})
	}

	sort.Slice(ranked, func(i, j int) bool {
		if ranked[i].rank != ranked[j].rank {
			return ranked[i].rank < ranked[j].rank
		}
		return ranked[i].index < ranked[j].index
	})

	start := min(offset, len(ranked))
	end := min(len(ranked), start+limit)
	page := make([]map[string]any, 0, end-start)
	for _, r := range ranked[start:end] {
		page = append(page, r.entry)
	}
	hint := "Call search(names=[...]) for exact parameter schemas (or pass include_schemas=true), then execute_readonly(code=...) or execute(code=...) with call_tool(name, params)."
	if includeSchemas {
		hint = "Run read-only tools with execute_readonly(code=...) or mutating tools with execute(code=...) via call_tool(name, params)."
	}
	return map[string]any{
		"tools":            page,
		"total":            len(ranked),
		"offset":           offset,
		"limit":            limit,
		"has_more":         start+len(page) < len(ranked),
		"categories":       categories,
		"catalog_revision": tools.CatalogRevision(defs),
		"hint":             hint,
	}, nil
}

func (e *Engine) getSchemas(args map[string]any) (map[string]any, error) {
	rawNames, ok := args["names"].([]any)
	if !ok || len(rawNames) == 0 || len(rawNames) > 20 {
		return nil, &CodeModeError{Message: "names must be a list of 1 to 20 tool names", Status: http.StatusBadRequest}
	}
	defs := e.exec.EnabledDefinitions()
	enabled := e.exec.DefinitionMap()
	schemas := make(map[string]any)
	unknown := make([]string, 0)
	seen := make(map[string]bool)

	for _, rn := range rawNames {
		s, ok := rn.(string)
		if !ok || strings.TrimSpace(s) == "" {
			return nil, &CodeModeError{Message: "Each tool name must be a non-empty string", Status: http.StatusBadRequest}
		}
		name := strings.TrimSpace(s)
		if seen[name] {
			continue
		}
		seen[name] = true
		tool, exists := enabled[name]
		if !exists {
			unknown = append(unknown, name)
			continue
		}
		roHint, _ := tool.Annotations["readOnlyHint"].(bool)
		destrHint, _ := tool.Annotations["destructiveHint"].(bool)
		idemHint, _ := tool.Annotations["idempotentHint"].(bool)
		owHint, _ := tool.Annotations["openWorldHint"].(bool)
		cat := tool.Category
		if cat == "" {
			cat = "other"
		}
		schemas[name] = map[string]any{
			"name":           tool.Name,
			"category":       cat,
			"description":    tool.Description,
			"inputSchema":    tool.InputSchema,
			"scopes":         tool.Scopes,
			"read_only":      roHint,
			"destructive":    destrHint,
			"idempotent":     idemHint,
			"open_world":     owHint,
			"execution_tool": tools.ExecutionToolLabel(tool),
		}
	}
	if len(schemas) == 0 {
		return nil, &CodeModeError{
			Message: "Unknown or disabled tool(s): " + strings.Join(unknown, ", "),
			Status:  http.StatusBadRequest,
		}
	}
	return map[string]any{
		"schemas":          schemas,
		"unknown":          unknown,
		"catalog_revision": tools.CatalogRevision(defs),
	}, nil
}

func strArg(v any) string {
	if v == nil {
		return ""
	}
	if s, ok := v.(string); ok {
		return s
	}
	return fmt.Sprint(v)
}

func parseBoundInt(raw any, def, minV, maxV int, field string) (int, error) {
	if raw == nil {
		return def, nil
	}
	if _, isBool := raw.(bool); isBool {
		return 0, &CodeModeError{Message: field + " must be an integer", Status: http.StatusBadRequest}
	}
	var n int
	switch v := raw.(type) {
	case int:
		n = v
	case int64:
		n = int(v)
	case float64:
		n = int(v)
	default:
		return 0, &CodeModeError{Message: field + " must be an integer", Status: http.StatusBadRequest}
	}
	return max(minV, min(n, maxV)), nil
}
