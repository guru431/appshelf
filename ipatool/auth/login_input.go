package main

import (
	"bufio"
	"errors"
	"io"
	"regexp"
	"strings"
)

func loginInput(input io.Reader, withCode bool) (string, string, error) {
	// Limit both lines together, including delimiters and the optional CR from a terminal.
	reader := bufio.NewReader(io.LimitReader(input, 65536+2+8))
	password, err := reader.ReadString('\n')
	if err != nil && (err != io.EOF || withCode) {
		return "", "", errors.New("password stdin could not be read")
	}
	password = strings.TrimSuffix(strings.TrimSuffix(password, "\n"), "\r")
	if password == "" || len(password) > 65536 {
		return "", "", errors.New("invalid password input")
	}
	if !withCode {
		return password, "", nil
	}
	code, err := reader.ReadString('\n')
	if err != nil && err != io.EOF {
		return "", "", errors.New("authentication code stdin could not be read")
	}
	code = strings.TrimSuffix(strings.TrimSuffix(code, "\n"), "\r")
	if matched, _ := regexp.MatchString("^[0-9]{6}$", code); !matched {
		return "", "", errors.New("invalid authentication code input")
	}
	return password, code, nil
}
