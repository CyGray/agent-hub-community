package store

import (
	"context"
	"database/sql"
	"errors"
	"fmt"
	"os"
	"strings"
)

type CodingWorkspace struct {
	WorkspaceID string  `json:"workspace_id"`
	OwnerUID    string  `json:"owner_uid"`
	OwnerEmail  string  `json:"owner_email"`
	ProjectID   string  `json:"project_id"`
	ProjectName *string `json:"project_name"`
	RepoPath    string  `json:"repo_path"`
	Path        string  `json:"path"`
	Branch      string  `json:"branch"`
	BaseRef     string  `json:"base_ref"`
	BaseCommit  string  `json:"base_commit"`
	Remote      *string `json:"remote"`
	RequestID   string  `json:"request_id"`
	Fingerprint string  `json:"fingerprint"`
	Status      string  `json:"status"`
	CreatedAt   string  `json:"created_at"`
	UpdatedAt   string  `json:"updated_at"`
}

func (s *Store) ListCodingWorkspaces(ctx context.Context, ownerUID, projectID string, includeMissing bool, limit int) ([]CodingWorkspace, error) {
	if limit <= 0 {
		limit = 20
	}
	if limit > 50 {
		limit = 50
	}
	wdb, err := s.WorkspacesDB()
	if err != nil {
		if os.IsNotExist(err) {
			return []CodingWorkspace{}, nil
		}
		return nil, err
	}
	clauses := []string{"owner_uid=?"}
	args := []any{ownerUID}
	if projectID != "" {
		clauses = append(clauses, "project_id=?")
		args = append(args, projectID)
	}
	if !includeMissing {
		clauses = append(clauses, "status='active'")
	}
	args = append(args, limit)
	rows, err := wdb.QueryContext(ctx, fmt.Sprintf(`
		SELECT workspace_id, owner_uid, owner_email, project_id, project_name,
		       repo_path, path, branch, base_ref, base_commit, remote,
		       request_id, fingerprint, status, created_at, updated_at
		FROM coding_workspaces
		WHERE %s
		ORDER BY created_at DESC LIMIT ?`, strings.Join(clauses, " AND ")), args...)
	if err != nil {
		return nil, err
	}
	defer rows.Close()

	var out []CodingWorkspace
	for rows.Next() {
		var w CodingWorkspace
		var pName, remote sql.NullString
		if err := rows.Scan(
			&w.WorkspaceID, &w.OwnerUID, &w.OwnerEmail, &w.ProjectID, &pName,
			&w.RepoPath, &w.Path, &w.Branch, &w.BaseRef, &w.BaseCommit, &remote,
			&w.RequestID, &w.Fingerprint, &w.Status, &w.CreatedAt, &w.UpdatedAt,
		); err != nil {
			return nil, err
		}
		w.ProjectName = nullStrPtr(pName)
		w.Remote = nullStrPtr(remote)
		out = append(out, w)
	}
	return out, rows.Err()
}

func (s *Store) GetCodingWorkspace(ctx context.Context, ownerUID, workspaceID string) (*CodingWorkspace, []map[string]any, error) {
	wdb, err := s.WorkspacesDB()
	if err != nil {
		if os.IsNotExist(err) {
			return nil, nil, fmt.Errorf("%w: Unknown coding workspace: %s", ErrNotFound, workspaceID)
		}
		return nil, nil, err
	}
	var w CodingWorkspace
	var pName, remote sql.NullString
	err = wdb.QueryRowContext(ctx, `
		SELECT workspace_id, owner_uid, owner_email, project_id, project_name,
		       repo_path, path, branch, base_ref, base_commit, remote,
		       request_id, fingerprint, status, created_at, updated_at
		FROM coding_workspaces
		WHERE workspace_id=? AND owner_uid=?`, workspaceID, ownerUID).Scan(
		&w.WorkspaceID, &w.OwnerUID, &w.OwnerEmail, &w.ProjectID, &pName,
		&w.RepoPath, &w.Path, &w.Branch, &w.BaseRef, &w.BaseCommit, &remote,
		&w.RequestID, &w.Fingerprint, &w.Status, &w.CreatedAt, &w.UpdatedAt,
	)
	if errors.Is(err, sql.ErrNoRows) {
		return nil, nil, fmt.Errorf("%w: Unknown coding workspace: %s", ErrNotFound, workspaceID)
	}
	if err != nil {
		return nil, nil, err
	}
	w.ProjectName = nullStrPtr(pName)
	w.Remote = nullStrPtr(remote)

	var audit []map[string]any
	if s.tableExists(ctx, wdb, "coding_workspace_audit") {
		aRows, qerr := wdb.QueryContext(ctx,
			"SELECT operation, detail, exit_code, created_at FROM coding_workspace_audit WHERE workspace_id=? ORDER BY id DESC LIMIT 20",
			workspaceID)
		if qerr == nil {
			for aRows.Next() {
				var op, detail, createdAt string
				var ec sql.NullInt64
				if aRows.Scan(&op, &detail, &ec, &createdAt) == nil {
					audit = append(audit, map[string]any{
						"operation":  op,
						"detail":     detail,
						"exit_code":  nullIntAny(ec),
						"created_at": createdAt,
					})
				}
			}
			aRows.Close()
		}
	}
	return &w, audit, nil
}
