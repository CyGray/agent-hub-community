package tools

import (
	"encoding/json"
	"fmt"
	"os"
	"path/filepath"
	"regexp"
	"sort"
	"strings"
	"time"
)

const (
	helpStaleDays = 90
	maxHelpContent = 60_000
)

var (
	frontMatterRe = regexp.MustCompile(`(?s)^---\n(.*?)\n---\n`)
	mcpCallRe     = regexp.MustCompile("(?s)```mcp_call\\n(.*?)```")
	dateRe        = regexp.MustCompile(`^\d{4}-\d{2}-\d{2}$`)
	slugRe        = regexp.MustCompile(`^[a-z0-9][a-z0-9-]{0,60}$`)
)

type docEntry struct {
	Name  string
	Kind  string
	Meta  map[string]string
	Body  string
	Tools []string
	Calls []docCall
	Err   string
}

type docCall struct {
	Tool      string         `json:"tool"`
	Arguments map[string]any `json:"arguments"`
}

func (e *Executor) toolEntry(t ToolDef) map[string]any {
	props, _ := t.InputSchema["properties"].(map[string]any)
	params := make(map[string]any, len(props))
	for k, v := range props {
		pm, _ := v.(map[string]any)
		item := map[string]any{
			"type":        pm["type"],
			"description": strVal(pm["description"]),
		}
		for _, opt := range []string{"enum", "minimum", "maximum"} {
			if val, exists := pm[opt]; exists {
				item[opt] = val
			}
		}
		params[k] = item
	}
	ro, _ := t.Annotations["readOnlyHint"].(bool)
	destr, _ := t.Annotations["destructiveHint"].(bool)
	ow, _ := t.Annotations["openWorldHint"].(bool)
	cat := t.Category
	if cat == "" {
		cat = "other"
	}
	req := t.InputSchema["required"]
	if req == nil {
		req = []string{}
	}
	return map[string]any{
		"name":        t.Name,
		"category":    cat,
		"summary":     FirstSentence(t.Description),
		"description": t.Description,
		"read_only":   ro,
		"destructive": destr,
		"open_world":  ow,
		"scopes":      t.Scopes,
		"required":    req,
		"parameters":  params,
	}
}

func (e *Executor) readDocs(kind, subDir string) []docEntry {
	dir := filepath.Join(e.cfg.DocsDir, subDir)
	entries, err := os.ReadDir(dir)
	if err != nil {
		return nil
	}
	var names []string
	for _, de := range entries {
		if !de.IsDir() && strings.HasSuffix(de.Name(), ".md") {
			names = append(names, de.Name())
		}
	}
	sort.Strings(names)

	docs := make([]docEntry, 0, len(names))
	for _, fn := range names {
		slug := strings.TrimSuffix(fn, ".md")
		raw, rerr := os.ReadFile(filepath.Join(dir, fn))
		if rerr != nil {
			docs = append(docs, docEntry{Name: slug, Kind: kind, Err: rerr.Error(), Meta: map[string]string{}})
			continue
		}
		text := string(raw)
		m := frontMatterRe.FindStringSubmatchIndex(text)
		if m == nil {
			docs = append(docs, docEntry{Name: slug, Kind: kind, Err: "missing front matter", Meta: map[string]string{}})
			continue
		}
		fmBlock := text[m[2]:m[3]]
		body := text[m[1]:]
		meta := make(map[string]string)
		parseErr := ""
		for _, line := range strings.Split(fmBlock, "\n") {
			if strings.TrimSpace(line) == "" {
				continue
			}
			k, v, ok := strings.Cut(line, ":")
			if !ok {
				parseErr = "invalid front matter line: " + strings.TrimSpace(line)
				break
			}
			meta[strings.TrimSpace(k)] = strings.TrimSpace(v)
		}
		var tools []string
		for _, item := range strings.Split(meta["tools"], ",") {
			if s := strings.TrimSpace(item); s != "" {
				tools = append(tools, s)
			}
		}
		var calls []docCall
		for _, cm := range mcpCallRe.FindAllStringSubmatch(body, -1) {
			var obj map[string]any
			if jerr := json.Unmarshal([]byte(cm[1]), &obj); jerr != nil {
				parseErr = "mcp_call block is not JSON: " + jerr.Error()
				break
			}
			tn, _ := obj["tool"].(string)
			if tn == "" {
				parseErr = `mcp_call block needs a "tool" string`
				break
			}
			args, ok := obj["arguments"].(map[string]any)
			if obj["arguments"] == nil {
				args = map[string]any{}
				ok = true
			}
			if !ok {
				parseErr = "mcp_call arguments must be an object"
				break
			}
			calls = append(calls, docCall{Tool: tn, Arguments: args})
		}
		docs = append(docs, docEntry{
			Name: slug, Kind: kind, Meta: meta, Body: body, Tools: tools, Calls: calls, Err: parseErr,
		})
	}
	return docs
}

type docsValidation struct {
	OK              bool
	Errors          []string
	Guides          int
	Examples        int
	Tools           int
	ToolsDocumented int
	Stale           map[string]bool
	StaleList       []string
	DocsUpdated     string
}

func (e *Executor) validateDocs(guides, examples []docEntry) docsValidation {
	byName := make(map[string]ToolDef, len(AllToolDefinitions))
	for _, d := range AllToolDefinitions {
		byName[d.Name] = d
	}
	referenced := make(map[string]bool)
	seen := make(map[string]bool)
	staleMap := make(map[string]bool)
	var staleList []string
	var errs []string
	maxUpdated := ""
	now := time.Now().UTC()

	checkSet := func(kind string, docs []docEntry, reqFields []string) {
		for _, doc := range docs {
			label := kind + " " + doc.Name
			if !slugRe.MatchString(doc.Name) {
				errs = append(errs, label+": filename must be a lowercase slug")
			}
			if seen[doc.Name] {
				errs = append(errs, label+": duplicate name")
			}
			seen[doc.Name] = true
			if doc.Err != "" {
				errs = append(errs, label+": "+doc.Err)
				continue
			}
			for _, f := range reqFields {
				if doc.Meta[f] == "" {
					errs = append(errs, label+": missing "+f)
				}
			}
			upd := doc.Meta["updated"]
			if upd != "" {
				if !dateRe.MatchString(upd) {
					errs = append(errs, label+": updated must be YYYY-MM-DD")
				} else if dt, perr := time.Parse("2006-01-02", upd); perr != nil {
					errs = append(errs, label+": updated is not a real date")
				} else {
					if int(now.Sub(dt).Hours()/24) > helpStaleDays {
						staleMap[doc.Name] = true
						staleList = append(staleList, doc.Name)
					}
					if upd > maxUpdated {
						maxUpdated = upd
					}
				}
			}
			declared := make(map[string]bool)
			for _, tn := range doc.Tools {
				declared[tn] = true
				referenced[tn] = true
				if _, ok := byName[tn]; !ok {
					errs = append(errs, label+": unknown tool "+tn)
				}
			}
			used := make(map[string]bool)
			for _, c := range doc.Calls {
				used[c.Tool] = true
				referenced[c.Tool] = true
				if _, ok := byName[c.Tool]; !ok {
					errs = append(errs, label+": mcp_call uses unknown tool "+c.Tool)
				}
			}
			if kind == "example" && len(used) > 0 && !equalSets(used, declared) {
				errs = append(errs, label+": tools metadata does not match calls")
			}
		}
	}

	checkSet("guide", guides, []string{"title", "summary", "updated", "tools", "boundaries"})
	checkSet("example", examples, []string{"title", "summary", "updated", "workflow", "tools"})

	for _, d := range AllToolDefinitions {
		if !referenced[d.Name] {
			errs = append(errs, "no guide or example mentions: "+d.Name)
		}
	}
	sort.Strings(staleList)
	if len(errs) > 50 {
		errs = errs[:50]
	}
	docCount := 0
	for _, d := range AllToolDefinitions {
		if referenced[d.Name] {
			docCount++
		}
	}
	return docsValidation{
		OK: len(errs) == 0, Errors: errs, Guides: len(guides), Examples: len(examples),
		Tools: len(AllToolDefinitions), ToolsDocumented: docCount, Stale: staleMap, StaleList: staleList, DocsUpdated: maxUpdated,
	}
}

func equalSets(a, b map[string]bool) bool {
	if len(a) != len(b) {
		return false
	}
	for k := range a {
		if !b[k] {
			return false
		}
	}
	return true
}

func (e *Executor) helpTools(args map[string]any) (map[string]any, error) {
	defs := e.EnabledDefinitions()
	query := strings.ToLower(optString(args, "query"))
	category := strings.ToLower(optString(args, "category"))
	roVal, hasRO, err := optBool(args, "read_only")
	if err != nil {
		return nil, err
	}
	limit, err := clampInt(args["limit"], 50, 1, 100)
	if err != nil {
		return nil, err
	}
	offset, err := clampInt(args["offset"], 0, 0, 10000)
	if err != nil {
		return nil, err
	}

	categories := make(map[string]int)
	var selected []map[string]any
	for _, d := range defs {
		cat := d.Category
		if cat == "" {
			cat = "other"
		}
		categories[cat]++
		entry := e.toolEntry(d)
		ro := entry["read_only"].(bool)
		if category != "" && cat != category {
			continue
		}
		if hasRO && roVal != ro {
			continue
		}
		if query != "" && !strings.Contains(strings.ToLower(d.Name+" "+d.Description), query) {
			continue
		}
		selected = append(selected, entry)
	}
	end := min(len(selected), offset+limit)
	start := min(offset, len(selected))
	page := selected[start:end]
	if page == nil {
		page = []map[string]any{}
	}
	return map[string]any{
		"tools":            page,
		"total":            len(selected),
		"offset":           offset,
		"limit":            limit,
		"has_more":         start+len(page) < len(selected),
		"categories":       categories,
		"catalog_revision": CatalogRevision(defs),
		"hint":             "Call get_tool_reference for exact schema and effects, get_guide for workflows, get_examples for validated calls.",
	}, nil
}

func (e *Executor) getToolReference(args map[string]any) (map[string]any, error) {
	defs := e.EnabledDefinitions()
	rev := CatalogRevision(defs)
	name := strings.TrimSpace(optString(args, "name"))
	if name == "" {
		all := make(map[string]any, len(defs))
		for _, d := range defs {
			all[d.Name] = e.toolEntry(d)
		}
		return map[string]any{"tools": all, "catalog_revision": rev}, nil
	}
	byName := e.DefinitionMap()
	tool, ok := byName[name]
	if !ok {
		return nil, fmt.Errorf("Unknown tool: %s", name)
	}
	entry := e.toolEntry(tool)
	entry["input_schema"] = tool.InputSchema
	var effects []string
	if entry["read_only"].(bool) {
		effects = append(effects, "Read-only: does not change Hub or host state.")
	} else {
		msg := "Writes: can change Hub state"
		if name == "write_file" || name == "run_command" {
			msg += " or host files"
		}
		effects = append(effects, msg+".")
	}
	if entry["destructive"].(bool) {
		effects = append(effects, "Destructive: can interrupt or remove work; confirm before calling.")
	}
	if entry["open_world"].(bool) {
		effects = append(effects, "Open world: may reach external hosts or the network.")
	}
	entry["effects"] = effects
	entry["auth"] = map[string]any{"scopes": tool.Scopes}

	guides := e.readDocs("guide", "guides")
	examples := e.readDocs("example", "examples")
	var refGuides []string
	for _, g := range guides {
		for _, t := range g.Tools {
			if t == name {
				refGuides = append(refGuides, g.Name)
				break
			}
		}
	}
	var refExamples []map[string]any
	for _, ex := range examples {
		for _, c := range ex.Calls {
			if c.Tool == name && len(refExamples) < 5 {
				refExamples = append(refExamples, map[string]any{
					"example": ex.Name, "title": ex.Meta["title"], "arguments": c.Arguments,
				})
			}
		}
	}
	entry["guides"] = refGuides
	entry["examples"] = refExamples
	entry["catalog_revision"] = rev
	return entry, nil
}

func (e *Executor) getGuide(args map[string]any) (map[string]any, error) {
	guides := e.readDocs("guide", "guides")
	examples := e.readDocs("example", "examples")
	val := e.validateDocs(guides, examples)
	rev := CatalogRevision(e.EnabledDefinitions())
	name := strings.TrimSpace(optString(args, "name"))
	if name == "" {
		limit, err := clampInt(args["limit"], 20, 1, 100)
		if err != nil {
			return nil, err
		}
		offset, err := clampInt(args["offset"], 0, 0, 10000)
		if err != nil {
			return nil, err
		}
		start := min(offset, len(guides))
		end := min(len(guides), start+limit)
		items := make([]map[string]any, 0, end-start)
		for _, d := range guides[start:end] {
			items = append(items, map[string]any{
				"name": d.Name, "title": d.Meta["title"], "summary": d.Meta["summary"],
				"updated": d.Meta["updated"], "tools": d.Tools, "source": "docs/mcp/guides/" + d.Name + ".md",
			})
		}
		return map[string]any{
			"guides": items, "total": len(guides), "offset": offset, "examples": len(examples),
			"docs_valid": val.OK, "docs_errors": val.Errors, "docs_updated": val.DocsUpdated, "catalog_revision": rev,
		}, nil
	}
	for _, d := range guides {
		if d.Name == name {
			if d.Err != "" {
				return nil, fmt.Errorf("Guide %s is unreadable: %s", name, d.Err)
			}
			body := strings.TrimSpace(d.Body)
			if len(body) > maxHelpContent {
				body = body[:maxHelpContent] + "\n[truncated]"
			}
			return map[string]any{
				"name": d.Name, "title": d.Meta["title"], "summary": d.Meta["summary"],
				"updated": d.Meta["updated"], "boundaries": d.Meta["boundaries"], "tools": d.Tools,
				"content": body, "source": "docs/mcp/guides/" + d.Name + ".md",
				"catalog_revision": rev, "stale": val.Stale[d.Name],
			}, nil
		}
	}
	return nil, fmt.Errorf("Unknown guide: %s", name)
}

func (e *Executor) getExamples(args map[string]any) (map[string]any, error) {
	guides := e.readDocs("guide", "guides")
	examples := e.readDocs("example", "examples")
	val := e.validateDocs(guides, examples)
	rev := CatalogRevision(e.EnabledDefinitions())
	name := strings.TrimSpace(optString(args, "name"))
	if name == "" {
		name = strings.TrimSpace(optString(args, "workflow"))
	}
	if name == "" {
		limit, err := clampInt(args["limit"], 20, 1, 100)
		if err != nil {
			return nil, err
		}
		offset, err := clampInt(args["offset"], 0, 0, 10000)
		if err != nil {
			return nil, err
		}
		start := min(offset, len(examples))
		end := min(len(examples), start+limit)
		items := make([]map[string]any, 0, end-start)
		for _, d := range examples[start:end] {
			items = append(items, map[string]any{
				"name": d.Name, "title": d.Meta["title"], "summary": d.Meta["summary"],
				"workflow": d.Meta["workflow"], "updated": d.Meta["updated"],
				"tools": d.Tools, "calls": len(d.Calls), "source": "docs/mcp/examples/" + d.Name + ".md",
			})
		}
		return map[string]any{
			"examples": items, "total": len(examples), "offset": offset,
			"docs_valid": val.OK, "docs_errors": val.Errors, "catalog_revision": rev,
		}, nil
	}
	for _, d := range examples {
		if d.Name == name {
			if d.Err != "" {
				return nil, fmt.Errorf("Example %s is unreadable: %s", name, d.Err)
			}
			body := strings.TrimSpace(d.Body)
			if len(body) > maxHelpContent {
				body = body[:maxHelpContent] + "\n[truncated]"
			}
			return map[string]any{
				"name": d.Name, "title": d.Meta["title"], "summary": d.Meta["summary"],
				"workflow": d.Meta["workflow"], "updated": d.Meta["updated"], "tools": d.Tools,
				"calls": d.Calls, "content": body, "source": "docs/mcp/examples/" + d.Name + ".md",
				"catalog_revision": rev, "valid": true, "problems": []string{},
			}, nil
		}
	}
	return nil, fmt.Errorf("Unknown example: %s", name)
}

func (e *Executor) getCapabilities(map[string]any) (map[string]any, error) {
	defs := e.EnabledDefinitions()
	names := make(map[string]bool, len(defs))
	categories := make(map[string]int)
	scopeSet := make(map[string]bool)
	for _, d := range defs {
		names[d.Name] = true
		cat := d.Category
		if cat == "" {
			cat = "other"
		}
		categories[cat]++
		for _, s := range d.Scopes {
			scopeSet[s] = true
		}
	}
	var scopes []string
	for s := range scopeSet {
		scopes = append(scopes, s)
	}
	sort.Strings(scopes)

	guides := e.readDocs("guide", "guides")
	examples := e.readDocs("example", "examples")
	val := e.validateDocs(guides, examples)

	return map[string]any{
		"server": map[string]any{
			"name":              "agent-hub",
			"version":           "2.0",
			"protocol_versions": []string{"2026-07-28", "2025-11-25", "2025-06-18", "2025-03-26"},
			"transport":         "streamable-http",
		},
		"catalog": map[string]any{
			"tools":      len(defs),
			"revision":   CatalogRevision(defs),
			"categories": categories,
		},
		"features": map[string]any{
			"help":              true,
			"code_mode":         e.cfg.CodeModeEnabled,
			"guides":            len(guides),
			"examples":          len(examples),
			"conversations":     names["list_conversations"],
			"orchestration":     names["start_conversation"],
			"insights":          names["get_hub_overview"],
			"file_access":       names["read_file"],
			"shell_access":      names["run_command"],
			"project_files":     names["list_files"] && names["edit_file"],
			"codegraph":         names["get_codegraph"] && names["get_codegraph_status"],
			"coding_workspaces": names["create_coding_workspace"],
		},
		"scopes": scopes,
		"documentation": map[string]any{
			"valid":    val.OK,
			"errors":   val.Errors,
			"updated":  val.DocsUpdated,
			"stale":    val.StaleList,
			"coverage": fmt.Sprintf("%d/%d tools referenced", val.ToolsDocumented, val.Tools),
		},
		"deferred": []string{
			"get_test_results: the Hub does not store structured test outcomes; read agent output instead.",
			"MCP resources and prompts: tools are the cross-client surface; resources may follow.",
			"Worktree deletion or cleanup: deliberately unavailable; list_worktrees is read-only.",
		},
	}, nil
}
