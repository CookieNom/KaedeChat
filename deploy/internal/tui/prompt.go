// Package tui drives the offline configuration editor. Terminal and plain
// prompts share all navigation, validation, and review decisions.
package tui

import (
	"bufio"
	"context"
	"errors"
	"fmt"
	"io"
	"os"
	"strconv"
	"strings"
	"unicode"

	"github.com/CookieNom/KaedeChat/deploy/internal/config"
	_ "github.com/CookieNom/KaedeChat/deploy/internal/tui/terminaldefaults"
	"github.com/charmbracelet/bubbles/key"
	tea "github.com/charmbracelet/bubbletea"
	"github.com/charmbracelet/huh"
	"github.com/charmbracelet/lipgloss"
	"github.com/charmbracelet/x/term"
)

var ErrCancel = errors.New("discarded changes")
var back = errors.New("back")

type UI struct {
	PreviewReplicas func(*config.Config) string
	in, out         *os.File
	reader          *bufio.Reader
	plain           bool
	ctx             context.Context
	active          string
}

func Available(in io.Reader, out io.Writer) bool {
	stdin, iok := in.(*os.File)
	stdout, ook := out.(*os.File)
	return iok && ook && term.IsTerminal(stdin.Fd()) && term.IsTerminal(stdout.Fd())
}
func New(ctx context.Context, in io.Reader, out io.Writer, plain bool) *UI {
	if !Available(in, out) {
		return nil
	}
	stdin, stdout := in.(*os.File), out.(*os.File)
	width, height, _ := term.GetSize(stdout.Fd())
	plain = plain || os.Getenv("TERM") == "dumb" || os.Getenv("TERM") == "" || os.Getenv("ACCESSIBLE") != "" || width < 35 || height < 12
	return &UI{in: stdin, out: stdout, reader: bufio.NewReader(stdin), plain: plain, ctx: ctx}
}
func clean(s string) string {
	return strings.Map(func(r rune) rune {
		if unicode.IsControl(r) {
			return ' '
		}
		return r
	}, s)
}
func (u *UI) Message(s string) { fmt.Fprintln(u.out, s) }
func (u *UI) line() (string, error) {
	s, err := u.reader.ReadString('\n')
	if err != nil {
		return "", ErrCancel
	}
	return strings.TrimSuffix(strings.TrimSuffix(s, "\n"), "\r"), nil
}
func (u *UI) run(field huh.Field) error {
	km := huh.NewDefaultKeyMap()
	km.Quit = key.NewBinding(key.WithKeys("ctrl+c", "esc"), key.WithHelp("esc", "back"))
	km.Select.Down.SetKeys("down", "j", "tab")
	km.Select.Up.SetKeys("up", "k", "shift+tab")
	width, height, _ := term.GetSize(u.out.Fd())
	var cancel bool
	form := huh.NewForm(huh.NewGroup(field)).WithAccessible(false).WithKeyMap(km)
	if u.active != "" && width >= 96 && height >= 17 {
		form.WithLayout(sidebar(u.active)).WithWidth(min(width-3, 120))
	} else {
		form.WithWidth(max(20, min(width-3, 90)))
	}
	form.WithProgramOptions(tea.WithInput(u.in), tea.WithOutput(u.out), tea.WithFilter(func(_ tea.Model, msg tea.Msg) tea.Msg {
		if k, ok := msg.(tea.KeyMsg); ok && k.Type == tea.KeyCtrlC {
			cancel = true
		}
		return msg
	}))
	err := form.RunWithContext(u.ctx)
	if cancel {
		return ErrCancel
	}
	if errors.Is(err, huh.ErrUserAborted) {
		return back
	}
	if err != nil {
		return errors.New("terminal input failed, retry with --plain")
	}
	return nil
}
func (u *UI) Choose(title, description string, choices ...string) (int, error) {
	if u.plain {
		fmt.Fprintln(u.out, title)
		if description != "" {
			fmt.Fprintln(u.out, description)
		}
		for i, label := range choices {
			fmt.Fprintf(u.out, "  %d. %s\n", i+1, label)
		}
		for {
			fmt.Fprint(u.out, "Choose a number or b to go back > ")
			raw, err := u.line()
			if err != nil {
				return 0, err
			}
			if raw == "b" {
				return 0, back
			}
			n, err := strconv.Atoi(raw)
			if err == nil && n >= 1 && n <= len(choices) {
				return n - 1, nil
			}
		}
	}
	options := make([]huh.Option[int], len(choices))
	for i, label := range choices {
		options[i] = huh.NewOption(label, i)
	}
	idx := 0
	_, height, _ := term.GetSize(u.out.Fd())
	title = lipgloss.NewStyle().Bold(true).Render(title)
	// Select.Height includes the title and description above the options.
	rows := lipgloss.Height(title) + lipgloss.Height(description) + len(choices)
	field := huh.NewSelect[int]().Title(title).Description(description).Options(options...).Height(min(rows, max(4, height-4))).Value(&idx)
	err := u.run(field)
	return idx, err
}
func (u *UI) Text(title, help, initial string, secret bool) (string, error) {
	if secret {
		initial = ""
	}
	if u.plain {
		fmt.Fprintln(u.out, title)
		if help != "" {
			fmt.Fprintln(u.out, help)
		}
		if secret {
			// Huh's accessible text input echoes its result. Read hidden values
			// directly from the terminal and never reuse a visible default.
			fmt.Fprint(u.out, "Hidden input, leave blank to go back > ")
			raw, err := term.ReadPassword(u.in.Fd())
			fmt.Fprintln(u.out)
			if err != nil {
				return "", ErrCancel
			}
			if len(raw) == 0 {
				return "", back
			}
			return string(raw), nil
		}
		if initial != "" {
			fmt.Fprintf(u.out, "Press Enter to keep %s. ", clean(initial))
		}
		fmt.Fprint(u.out, "Type :back to go back > ")
		value, err := u.line()
		if err != nil {
			return "", err
		}
		if value == ":back" {
			return "", back
		}
		if value == "" {
			value = initial
		}
		return value, nil
	}
	value := clean(initial)
	field := huh.NewInput().Title(title).Description(help).Value(&value).CharLimit(65536)
	if secret {
		field.EchoMode(huh.EchoModePassword)
	}
	err := u.run(field)
	if err == nil && secret && value == "" {
		return "", back
	}
	return value, err
}
func (u *UI) Back(err error) bool { return errors.Is(err, back) }

type sidebar string

func (sidebar) GroupWidth(_ *huh.Form, _ *huh.Group, width int) int { return width - 28 }
func (id sidebar) View(f *huh.Form) string {
	content := huh.LayoutDefault.View(f)
	if content == "" {
		return ""
	}
	lines := []string{"  Configuration", ""}
	for _, section := range sections {
		prefix := "  "
		if section.id == string(id) {
			prefix = "> "
		}
		lines = append(lines, prefix+section.label)
	}
	left := lipgloss.NewStyle().Width(28).Render(strings.Join(lines, "\n"))
	return lipgloss.JoinHorizontal(lipgloss.Top, left, content)
}
