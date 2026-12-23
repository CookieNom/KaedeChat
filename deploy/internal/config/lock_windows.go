package config

import (
	"errors"
	"io"
	"os"
	"path/filepath"
	"strings"
	"unsafe"

	"golang.org/x/sys/windows"
)

var unsafeFile = errors.New("expected an operator-owned file with a protected owner-only Windows ACL and no links")

// Set the owner and protected DACL at creation, before writing any bytes.
// os.Chmod on Windows only toggles the read-only attribute.
func attributes() (*windows.SecurityAttributes, error) {
	user, err := windows.GetCurrentProcessToken().GetTokenUser()
	if err != nil {
		return nil, err
	}
	sid := user.User.Sid.String()
	sd, err := windows.SecurityDescriptorFromString("O:" + sid + "D:P(A;;FA;;;" + sid + ")")
	if err != nil {
		return nil, err
	}
	return &windows.SecurityAttributes{Length: uint32(unsafe.Sizeof(windows.SecurityAttributes{})), SecurityDescriptor: sd}, nil
}
func validateHandle(h windows.Handle, dir bool) error {
	var info windows.ByHandleFileInformation
	if err := windows.GetFileInformationByHandle(h, &info); err != nil {
		return err
	}
	attrs := info.FileAttributes
	if attrs&windows.FILE_ATTRIBUTE_REPARSE_POINT != 0 || (attrs&windows.FILE_ATTRIBUTE_DIRECTORY != 0) != dir || (!dir && info.NumberOfLinks != 1) {
		return unsafeFile
	}
	sd, err := windows.GetSecurityInfo(h, windows.SE_FILE_OBJECT, windows.OWNER_SECURITY_INFORMATION|windows.DACL_SECURITY_INFORMATION)
	if err != nil {
		return err
	}
	owner, _, err := sd.Owner()
	if err != nil || owner == nil {
		return unsafeFile
	}
	user, err := windows.GetCurrentProcessToken().GetTokenUser()
	if err != nil || !owner.Equals(user.User.Sid) {
		return unsafeFile
	}
	control, _, err := sd.Control()
	if err != nil || control&windows.SE_DACL_PROTECTED == 0 {
		return unsafeFile
	}
	acl, _, err := sd.DACL()
	if err != nil || acl == nil || acl.AceCount != 1 {
		return unsafeFile
	}
	var ace *windows.ACCESS_ALLOWED_ACE
	if windows.GetAce(acl, 0, &ace) != nil || ace.Header.AceType != windows.ACCESS_ALLOWED_ACE_TYPE || ace.Header.AceFlags != 0 {
		return unsafeFile
	}
	trustee := (*windows.SID)(unsafe.Pointer(&ace.SidStart))
	if !owner.Equals(trustee) {
		return unsafeFile
	}
	return nil
}
func winPath(path string) (*uint16, error) {
	// Disallow NTFS alternate data streams and device paths.
	if strings.Contains(strings.TrimPrefix(path, filepath.VolumeName(path)), ":") || strings.HasPrefix(filepath.VolumeName(path), `\\`) {
		return nil, unsafeFile
	}
	return windows.UTF16PtrFromString(path)
}
func privateDir(path string) error {
	ptr, err := winPath(path)
	if err != nil {
		return err
	}
	sa, err := attributes()
	if err != nil {
		return err
	}
	if err = windows.CreateDirectory(ptr, sa); err != nil {
		return &os.PathError{Op: "mkdir", Path: path, Err: err}
	}
	return check(path, true)
}
func openWindows(path string, dir bool, mode uint32) (*os.File, error) {
	ptr, err := winPath(path)
	if err != nil {
		return nil, err
	}
	access := uint32(windows.GENERIC_READ)
	sharing := uint32(windows.FILE_SHARE_READ)
	flags := uint32(windows.FILE_FLAG_OPEN_REPARSE_POINT)
	if dir {
		flags |= windows.FILE_FLAG_BACKUP_SEMANTICS
	}
	var sa *windows.SecurityAttributes
	if mode != windows.OPEN_EXISTING {
		sa, err = attributes()
		if err != nil {
			return nil, err
		}
		access |= windows.GENERIC_WRITE
		sharing = 0
	}
	h, err := windows.CreateFile(ptr, access, sharing, sa, mode, flags, 0)
	if err != nil {
		return nil, &os.PathError{Op: "open", Path: path, Err: err}
	}
	if err = validateHandle(h, dir); err != nil {
		windows.CloseHandle(h)
		return nil, err
	}
	return os.NewFile(uintptr(h), path), nil
}
func check(path string, dir bool) error {
	f, err := openWindows(path, dir, windows.OPEN_EXISTING)
	if err != nil {
		return err
	}
	return f.Close()
}
func private(path string) ([]byte, error) {
	f, err := openWindows(path, false, windows.OPEN_EXISTING)
	if err != nil {
		return nil, err
	}
	defer f.Close()
	return io.ReadAll(f)
}
func CreatePrivate(path string) (*os.File, error) {
	return openWindows(path, false, windows.CREATE_NEW)
}
func stageFile(dir string) (*os.File, error) {
	nonce, err := random(16)
	if err != nil {
		return nil, err
	}
	return CreatePrivate(filepath.Join(dir, ".staging-"+nonce))
}
func lock(path string) (func(), error) {
	// OPEN_ALWAYS with no sharing takes a nonblocking exclusive handle. The OS
	// releases it on process exit, including crashes and cancelled edits.
	f, err := openWindows(path, false, windows.OPEN_ALWAYS)
	if err != nil {
		return nil, err
	}
	return func() { f.Close() }, nil
}
