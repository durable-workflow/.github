package client

import (
	"context"
	"encoding/json"
	"errors"
	"math"
	"net/http"
	"net/url"
	"regexp"
	"strings"
	"time"
	"unicode/utf8"
)

// The names the Server accepts. A dot segment is refused separately, because
// HTTP intermediaries resolve it in a request path.
var namespacePattern = regexp.MustCompile(`^[A-Za-z0-9._-]{1,128}$`)

const (
	defaultNamespaceRetentionDays = 30
	maxNamespaceDescription       = 1000
	// The Server's largest workflow timeout, 100 years of 365 days.
	maxNamespaceTimeoutSeconds = 3_153_600_000
)

// NamespaceRetentionMode says how long a namespace keeps the history of
// closed runs. A newer Server may report a mode that this release doesn't
// name.
type NamespaceRetentionMode string

const (
	// NamespaceRetentionBounded prunes a closed run's history after the
	// namespace's RetentionDays.
	NamespaceRetentionBounded NamespaceRetentionMode = "bounded"
	// NamespaceRetentionForever keeps history until it is deleted
	// explicitly. RetentionDays is zero.
	NamespaceRetentionForever NamespaceRetentionMode = "forever"
)

// NamespaceDescription is the Server's configuration of one namespace.
type NamespaceDescription struct {
	// Name is the namespace's name, which the Server keeps in lower case.
	Name string
	// Description is empty when none is set.
	Description string
	// Status is the namespace's status, such as active.
	Status string
	// RetentionMode says whether closed runs' history is pruned.
	RetentionMode NamespaceRetentionMode
	// RetentionDays is how many days a closed run's history is kept. It is
	// zero when RetentionMode is NamespaceRetentionForever.
	RetentionDays int
	// DefaultActivityStartToCloseTimeout is the start-to-close timeout the
	// Server records for an activity that sets no start-to-close,
	// schedule-to-close or heartbeat timeout.
	DefaultActivityStartToCloseTimeout time.Duration
	// MaxWorkflowExecutionTimeout is the longest workflow execution timeout.
	// A start that omits the timeout gets it, and a longer request is
	// shortened to it. Zero means no maximum.
	MaxWorkflowExecutionTimeout time.Duration
	// MaxWorkflowRunTimeout is the same for the run timeout.
	MaxWorkflowRunTimeout time.Duration
	// ExternalPayloadStorage is the namespace's external payload storage
	// policy, or nil when none is configured.
	ExternalPayloadStorage *NamespaceExternalStorage
	// The times are zero when the Server reports none.
	CreatedAt time.Time
	UpdatedAt time.Time
}

// NamespaceExternalStorage is a namespace's external payload storage policy.
type NamespaceExternalStorage struct {
	// Driver names the storage driver, such as local.
	Driver string
	// Enabled reports whether new payloads can be stored externally.
	Enabled bool
	// ThresholdBytes is the encoded size above which clients store a payload
	// externally. Zero means the policy sets none.
	ThresholdBytes int64
	// Config holds the driver's settings. It is nil when there are none.
	Config map[string]any
}

// CreateNamespaceOptions configures CreateNamespace. The zero value keeps
// closed runs' history for 30 days and uses the Server's other defaults.
type CreateNamespaceOptions struct {
	// Description is at most 1000 characters. Empty sets none.
	Description string
	// RetentionDays is how many days a closed run's history is kept, which
	// the Server accepts from 1 to 365. Zero sends 30.
	RetentionDays int
	// DefaultActivityStartToCloseTimeout is whole seconds. Zero uses the
	// Server's default of one hour.
	DefaultActivityStartToCloseTimeout time.Duration
	// MaxWorkflowExecutionTimeout is whole seconds, at most 3,153,600,000.
	// Zero sets no maximum.
	MaxWorkflowExecutionTimeout time.Duration
	// MaxWorkflowRunTimeout is whole seconds, at most 3,153,600,000. Zero
	// sets no maximum.
	MaxWorkflowRunTimeout time.Duration
}

// NamespaceUpdate selects the settings UpdateNamespace changes. A nil field,
// or a zero RetentionDays, leaves that setting unchanged.
type NamespaceUpdate struct {
	// Description replaces the description with at most 1000 characters. A
	// pointer to an empty string empties it.
	Description *string
	// RetentionDays is how many days a closed run's history is kept, which
	// the Server accepts from 1 to 365. The next retention pass applies it,
	// also to runs that have already closed.
	RetentionDays int
	// DefaultActivityStartToCloseTimeout is whole seconds and applies to
	// activities scheduled after the update. A pointer to zero restores the
	// Server's default of one hour.
	DefaultActivityStartToCloseTimeout *time.Duration
	// MaxWorkflowExecutionTimeout is whole seconds, at most 3,153,600,000,
	// and applies to workflows started after the update. A pointer to zero
	// clears the maximum.
	MaxWorkflowExecutionTimeout *time.Duration
	// MaxWorkflowRunTimeout is the same for the run timeout.
	MaxWorkflowRunTimeout *time.Duration
}

// NamespaceExternalStorageOptions configures SetNamespaceExternalStorage.
type NamespaceExternalStorageOptions struct {
	// Driver names the storage driver and is required. Native Server stores
	// payloads only with the local driver.
	Driver string
	// Disabled keeps the policy but stops new payloads from being stored.
	Disabled bool
	// ThresholdBytes is the encoded size above which clients store a payload
	// externally. Zero sets none.
	ThresholdBytes int64
	// Config holds the driver's settings. From the local driver's, Native
	// Server keeps uri, a file:// root on the Server's host. Without one it
	// uses its default directory for the namespace.
	Config map[string]any
}

// NamespaceDeletion reports what DeleteNamespace deleted.
type NamespaceDeletion struct {
	// Name is the deleted namespace.
	Name string
	// Deleted counts the deleted records by kind. Kinds with none are absent.
	Deleted map[string]int64
	// PayloadCleanup counts the externally stored payloads still to delete.
	PayloadCleanup NamespacePayloadCleanup
}

// NamespacePayloadCleanup counts a deleted namespace's stored payloads that
// the Server has yet to delete. The namespace itself is gone, and the Server's
// payload cleanup passes retry these deletions.
type NamespacePayloadCleanup struct {
	// Pending counts every payload still to delete.
	Pending int64
	// Failed counts the pending ones whose last attempt failed.
	Failed int64
	// Blocked counts the pending ones that a backup hold delays.
	Blocked int64
}

type namespaceResponse struct {
	Name                         string  `json:"name"`
	Description                  *string `json:"description"`
	Status                       string  `json:"status"`
	RetentionMode                string  `json:"retention_mode"`
	RetentionDays                *int    `json:"retention_days"`
	DefaultActivityStartToClose  *int64  `json:"default_activity_start_to_close_timeout_seconds"`
	MaxWorkflowExecutionTimeout  *int64  `json:"max_workflow_execution_timeout_seconds"`
	MaxWorkflowRunTimeoutSeconds *int64  `json:"max_workflow_run_timeout_seconds"`
	ExternalPayloadStorage       *struct {
		Driver         string          `json:"driver"`
		Enabled        bool            `json:"enabled"`
		ThresholdBytes *int64          `json:"threshold_bytes"`
		Config         json.RawMessage `json:"config"`
	} `json:"external_payload_storage"`
	CreatedAt *string `json:"created_at"`
	UpdatedAt *string `json:"updated_at"`
}

func (r namespaceResponse) description() (NamespaceDescription, bool) {
	created, createdOK := listTime(r.CreatedAt)
	updated, updatedOK := listTime(r.UpdatedAt)
	activity, activityOK := namespaceSeconds(r.DefaultActivityStartToClose)
	execution, executionOK := namespaceSeconds(r.MaxWorkflowExecutionTimeout)
	run, runOK := namespaceSeconds(r.MaxWorkflowRunTimeoutSeconds)
	if r.Name == "" || !createdOK || !updatedOK || !activityOK || !executionOK || !runOK {
		return NamespaceDescription{}, false
	}
	description := NamespaceDescription{
		Name:                               r.Name,
		Description:                        optional(r.Description),
		Status:                             r.Status,
		RetentionMode:                      NamespaceRetentionMode(r.RetentionMode),
		DefaultActivityStartToCloseTimeout: activity,
		MaxWorkflowExecutionTimeout:        execution,
		MaxWorkflowRunTimeout:              run,
		CreatedAt:                          created,
		UpdatedAt:                          updated,
	}
	if r.RetentionDays != nil {
		description.RetentionDays = *r.RetentionDays
	}
	if storage := r.ExternalPayloadStorage; storage != nil {
		policy := &NamespaceExternalStorage{Driver: storage.Driver, Enabled: storage.Enabled, Config: describedObject(describedText(storage.Config))}
		if storage.ThresholdBytes != nil {
			policy.ThresholdBytes = *storage.ThresholdBytes
		}
		description.ExternalPayloadStorage = policy
	}
	return description, true
}

func namespaceSeconds(seconds *int64) (time.Duration, bool) {
	if seconds == nil {
		return 0, true
	}
	// The Server's activity default has no practical limit, and a Duration
	// holds about 292 years.
	if *seconds > math.MaxInt64/int64(time.Second) {
		return math.MaxInt64, true
	}
	return time.Duration(*seconds) * time.Second, *seconds >= 0
}

// ListNamespaces lists the namespaces the client's credential can see, in the
// order they were created. A credential bound to one namespace sees only that
// one. The listing isn't paged.
//
// A response that doesn't hold together returns an *Error with Code
// "invalid_namespace_response".
func (c *Client) ListNamespaces(ctx context.Context) ([]NamespaceDescription, error) {
	const operation = "list namespaces"
	if c == nil || c.http == nil {
		return nil, errors.New("list namespaces requires a configured client")
	}
	var response struct {
		Namespaces *[]namespaceResponse `json:"namespaces"`
	}
	if err := c.request(ctx, operation, http.MethodGet, "/api/namespaces", nil, &response); err != nil {
		return nil, err
	}
	if response.Namespaces == nil {
		return nil, c.invalidNamespace(operation)
	}
	namespaces := make([]NamespaceDescription, 0, len(*response.Namespaces))
	for _, entry := range *response.Namespaces {
		namespace, ok := entry.description()
		if !ok {
			return nil, c.invalidNamespace(operation)
		}
		namespaces = append(namespaces, namespace)
	}
	return namespaces, nil
}

// DescribeNamespace returns the configuration of the namespace name, which
// needn't be the client's own. An unknown namespace returns an *Error with
// Code "namespace_not_found" and StatusCode 404.
func (c *Client) DescribeNamespace(ctx context.Context, name string) (NamespaceDescription, error) {
	return c.namespace(ctx, "describe namespace", http.MethodGet, name, "", nil)
}

// CreateNamespace creates the namespace name, of 1 to 128 ASCII letters,
// digits, periods, underscores and hyphens, and returns its configuration.
// The Server keeps names in lower case. It needs an admin credential.
//
// A name in use returns an *Error with Code "namespace_already_exists" and
// StatusCode 409, and a setting the Server refuses one with Code
// "invalid_namespace_definition" and StatusCode 422. CreateNamespace sends
// one request and doesn't retry it.
func (c *Client) CreateNamespace(ctx context.Context, name string, options CreateNamespaceOptions) (NamespaceDescription, error) {
	if options.RetentionDays < 0 {
		return NamespaceDescription{}, errors.New("namespace retention days can't be negative")
	}
	body := map[string]any{"name": name, "description": nil, "retention_days": defaultNamespaceRetentionDays}
	if options.Description != "" {
		if err := setNamespaceDescription(body, options.Description); err != nil {
			return NamespaceDescription{}, err
		}
	}
	if options.RetentionDays != 0 {
		body["retention_days"] = options.RetentionDays
	}
	for _, setting := range []namespaceTimeout{
		{activityDefaultField, &options.DefaultActivityStartToCloseTimeout},
		{executionMaximumField, &options.MaxWorkflowExecutionTimeout},
		{runMaximumField, &options.MaxWorkflowRunTimeout},
	} {
		if *setting.value == 0 {
			continue
		}
		if err := setting.set(body); err != nil {
			return NamespaceDescription{}, err
		}
	}
	return c.namespace(ctx, "create namespace", http.MethodPost, name, "", body)
}

// UpdateNamespace changes the settings that update selects and returns the
// namespace's new configuration. It needs an admin credential.
//
// An unknown namespace returns an *Error with Code "namespace_not_found" and
// StatusCode 404, and a setting the Server refuses one with Code
// "invalid_namespace_definition" and StatusCode 422. The Server also refuses
// RetentionDays that way for a namespace whose RetentionMode is
// NamespaceRetentionForever.
func (c *Client) UpdateNamespace(ctx context.Context, name string, update NamespaceUpdate) (NamespaceDescription, error) {
	if update.RetentionDays < 0 {
		return NamespaceDescription{}, errors.New("namespace retention days can't be negative")
	}
	body := map[string]any{}
	if update.Description != nil {
		if err := setNamespaceDescription(body, *update.Description); err != nil {
			return NamespaceDescription{}, err
		}
	}
	if update.RetentionDays != 0 {
		body["retention_days"] = update.RetentionDays
	}
	for _, setting := range []namespaceTimeout{
		{activityDefaultField, update.DefaultActivityStartToCloseTimeout},
		{executionMaximumField, update.MaxWorkflowExecutionTimeout},
		{runMaximumField, update.MaxWorkflowRunTimeout},
	} {
		if setting.value == nil {
			continue
		}
		if err := setting.set(body); err != nil {
			return NamespaceDescription{}, err
		}
	}
	return c.namespace(ctx, "update namespace", http.MethodPut, name, "", body)
}

// SetNamespaceExternalStorage replaces the external payload storage policy of
// the namespace name and returns the namespace's configuration. It needs an
// admin credential. Payloads already stored stay readable.
//
// Driver and Config are sent as given. Native Server refuses a driver other
// than local with an *Error whose Code is
// "development_external_storage_driver_unqualified" and StatusCode 422.
func (c *Client) SetNamespaceExternalStorage(ctx context.Context, name string, options NamespaceExternalStorageOptions) (NamespaceDescription, error) {
	if options.Driver == "" {
		return NamespaceDescription{}, errors.New("namespace external storage requires a driver")
	}
	if options.ThresholdBytes < 0 {
		return NamespaceDescription{}, errors.New("namespace external storage threshold can't be negative")
	}
	body := map[string]any{"driver": options.Driver, "enabled": !options.Disabled}
	if options.ThresholdBytes != 0 {
		body["threshold_bytes"] = options.ThresholdBytes
	}
	if options.Config != nil {
		body["config"] = options.Config
	}
	return c.namespace(ctx, "set namespace external storage", http.MethodPut, name, "/external-storage", body)
}

// DeleteNamespace deletes the namespace name with everything in it: its
// workflows, open or closed, their history, schedules, workers and stored
// payloads. It can't be undone. It needs an admin credential.
//
// The namespace is gone once DeleteNamespace returns without an error, also
// when PayloadCleanup reports stored payloads still to delete. An unknown
// namespace returns an *Error with Code "namespace_not_found" and StatusCode
// 404. DeleteNamespace sends one request and doesn't retry it, so a call
// repeated after a lost response returns that error.
func (c *Client) DeleteNamespace(ctx context.Context, name string) (NamespaceDeletion, error) {
	const operation = "delete namespace"
	path, err := c.namespacePath(operation, name)
	if err != nil {
		return NamespaceDeletion{}, err
	}
	var response struct {
		Name           string          `json:"name"`
		Status         string          `json:"status"`
		Deleted        json.RawMessage `json:"deleted"`
		PayloadCleanup struct {
			Pending int64 `json:"pending"`
			Failed  int64 `json:"failed"`
			Blocked int64 `json:"blocked"`
		} `json:"external_payload_cleanup"`
	}
	if err := c.request(ctx, operation, http.MethodDelete, path, nil, &response); err != nil {
		return NamespaceDeletion{}, err
	}
	deleted := map[string]int64{}
	// PHP-compatible writers spell an empty object [].
	if text := string(response.Deleted); text != "" && text != "[]" && json.Unmarshal(response.Deleted, &deleted) != nil {
		return NamespaceDeletion{}, c.invalidNamespace(operation)
	}
	if !strings.EqualFold(response.Name, name) || response.Status != "deleted" {
		return NamespaceDeletion{}, c.invalidNamespace(operation)
	}
	return NamespaceDeletion{Name: response.Name, Deleted: deleted, PayloadCleanup: NamespacePayloadCleanup(response.PayloadCleanup)}, nil
}

// namespace sends one request about the namespace name and reads the
// configuration the Server answers with. A POST creates it.
func (c *Client) namespace(ctx context.Context, operation, method, name, suffix string, body any) (NamespaceDescription, error) {
	path, err := c.namespacePath(operation, name)
	if err != nil {
		return NamespaceDescription{}, err
	}
	if method == http.MethodPost {
		path = "/api/namespaces"
	}
	var response namespaceResponse
	if err := c.request(ctx, operation, method, path+suffix, body, &response); err != nil {
		return NamespaceDescription{}, err
	}
	description, ok := response.description()
	if !ok || !strings.EqualFold(description.Name, name) {
		return NamespaceDescription{}, c.invalidNamespace(operation)
	}
	return description, nil
}

func (c *Client) namespacePath(operation, name string) (string, error) {
	if c == nil || c.http == nil {
		return "", errors.New(operation + " requires a configured client")
	}
	if !namespacePattern.MatchString(name) || name == "." || name == ".." {
		return "", errors.New("namespace name must be 1 to 128 ASCII letters, digits, periods, underscores and hyphens, and not . or ..")
	}
	return "/api/namespaces/" + url.PathEscape(name), nil
}

func (c *Client) invalidNamespace(operation string) *Error {
	return &Error{Operation: operation, Endpoint: c.http.Endpoint(), Code: "invalid_namespace_response"}
}

func setNamespaceDescription(body map[string]any, text string) error {
	if !utf8.ValidString(text) || utf8.RuneCountInString(text) > maxNamespaceDescription {
		return errors.New("namespace description must be UTF-8 of at most 1000 characters")
	}
	body["description"] = text
	return nil
}

const (
	activityDefaultField  = "default_activity_start_to_close_timeout_seconds"
	executionMaximumField = "max_workflow_execution_timeout_seconds"
	runMaximumField       = "max_workflow_run_timeout_seconds"
)

type namespaceTimeout struct {
	field string
	value *time.Duration
}

// set adds the setting to body. Zero resets it, which the Server spells null.
func (t namespaceTimeout) set(body map[string]any) error {
	value := *t.value
	if value < 0 || value%time.Second != 0 {
		return errors.New(t.field + " must be a positive number of whole seconds")
	}
	if t.field != activityDefaultField && value/time.Second > maxNamespaceTimeoutSeconds {
		return errors.New(t.field + " must be at most 3,153,600,000 seconds")
	}
	if value == 0 {
		body[t.field] = nil
		return nil
	}
	body[t.field] = int64(value / time.Second)
	return nil
}
