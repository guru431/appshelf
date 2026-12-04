package main

import (
	"strings"
	"testing"
)

func TestLoginInput(t *testing.T) {
	for _, test := range []struct {
		input    string
		withCode bool
		wantCode string
		valid    bool
	}{
		{"fake-password\n", false, "", true},
		{"fake-password\n012345\n", true, "012345", true},
		{"fake-password\r\n012345\r\n", true, "012345", true},
		{"fake-password", true, "", false},
		{"fake-password\n", true, "", false},
		{"fake-password\nsecret-123456", true, "", false},
	} {
		password, code, err := loginInput(strings.NewReader(test.input), test.withCode)
		if test.valid && (err != nil || password != "fake-password" || code != test.wantCode) {
			t.Fatal("valid stdin rejected")
		}
		if !test.valid && (err == nil || password != "" || code != "") {
			t.Fatal("invalid stdin accepted")
		}
	}
	if _, _, err := loginInput(strings.NewReader(strings.Repeat("x", 65537)), false); err == nil {
		t.Fatal("oversized password accepted")
	}
}
