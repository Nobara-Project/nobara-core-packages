#!/usr/bin/bash

# always refresh repo metadata first
pkcon refresh force

if [[ $1 == 'remove' ]]; then
	# PackageKit's dnf5 backend fails (with no message) to remove a package
	# that others require; dnf5 removes those along with it
	pkexec dnf5 remove -y "${@:2}"
else
	pkcon $1 -y $2 $3 $4 $5 $6 $7 $8 $9
fi

if [[ $1 == 'install' ]]; then
	if [[ ! -z $(rpm -qa| grep -i $2) ]]; then
		zenity --notification --text="$2 has been installed!" && export SUCCESS=yes
	else
		zenity --notification --text="$2 $1 has failed!" && export SUCCESS=no
	fi
fi

if [[ $1 == 'remove' ]]; then
	if [[ -z $(rpm -qa| grep -i $2) ]]; then
		zenity --notification --text="$2 has been removed!" && export SUCCESS=yes
	else
		zenity --notification --text="$2 $1 has failed!" && export SUCCESS=no
	fi
fi


