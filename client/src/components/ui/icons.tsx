import {
	Add01Icon,
	Alert02Icon,
	AlertCircleIcon as AlertCircle,
	Archive01Icon,
	ArrowDown01Icon,
	ArrowDown02Icon,
	ArrowLeft01Icon,
	ArrowLeft02Icon,
	ArrowRight01Icon,
	ArrowRight02Icon,
	ArrowUp01Icon,
	ArrowUp02Icon,
	Cancel01Icon,
	CancelCircleIcon,
	CheckmarkCircle02Icon,
	Copy01Icon,
	Delete02Icon,
	Download01Icon,
	Edit02Icon,
	FileTextIcon as FileTextGraphic,
	FileUploadIcon,
	InformationCircleIcon,
	ListViewIcon,
	Loading03Icon,
	Menu01Icon,
	Mic01Icon,
	MoreHorizontalIcon as MoreHorizontal,
	Refresh01Icon,
	Search01Icon,
	Share01Icon,
	SidebarLeftIcon,
	Square01Icon,
	Tick02Icon,
} from "@hugeicons/core-free-icons";
import { HugeiconsIcon, type HugeiconsIconProps } from "@hugeicons/react";

function createIcon(icon: HugeiconsIconProps["icon"]) {
	return function Icon(props: Omit<HugeiconsIconProps, "icon">) {
		return <HugeiconsIcon icon={icon} {...props} />;
	};
}

export const AlertCircleIcon = createIcon(AlertCircle);
export const ArchiveIcon = createIcon(Archive01Icon);
export const ArrowDownIcon = createIcon(ArrowDown02Icon);
export const ArrowLeftIcon = createIcon(ArrowLeft02Icon);
export const ArrowRightIcon = createIcon(ArrowRight02Icon);
export const ArrowUpIcon = createIcon(ArrowUp02Icon);
export const CheckIcon = createIcon(Tick02Icon);
export const ChevronDownIcon = createIcon(ArrowDown01Icon);
export const ChevronLeftIcon = createIcon(ArrowLeft01Icon);
export const ChevronRightIcon = createIcon(ArrowRight01Icon);
export const ChevronUpIcon = createIcon(ArrowUp01Icon);
export const CircleCheckIcon = createIcon(CheckmarkCircle02Icon);
export const DownloadIcon = createIcon(Download01Icon);
export const FilesIcon = createIcon(Copy01Icon);
export const FileTextIcon = createIcon(FileTextGraphic);
export const FileText = FileTextIcon;
export const FileUpIcon = createIcon(FileUploadIcon);
export const InfoIcon = createIcon(InformationCircleIcon);
export const ListIcon = createIcon(ListViewIcon);
export const LoaderIcon = createIcon(Loading03Icon);
export const Loader2Icon = LoaderIcon;
export const LoaderCircleIcon = LoaderIcon;
export const MenuIcon = createIcon(Menu01Icon);
export const MicIcon = createIcon(Mic01Icon);
export const MoreHorizontalIcon = createIcon(MoreHorizontal);
export const OctagonXIcon = createIcon(CancelCircleIcon);
export const PanelLeftIcon = createIcon(SidebarLeftIcon);
export const PencilIcon = createIcon(Edit02Icon);
export const PlusIcon = createIcon(Add01Icon);
export const RefreshCwIcon = createIcon(Refresh01Icon);
export const SearchIcon = createIcon(Search01Icon);
export const ShareIcon = createIcon(Share01Icon);
export const SquareIcon = createIcon(Square01Icon);
export const TrashIcon = createIcon(Delete02Icon);
export const Trash2Icon = TrashIcon;
export const TriangleAlertIcon = createIcon(Alert02Icon);
export const XCircleIcon = createIcon(CancelCircleIcon);
export const XIcon = createIcon(Cancel01Icon);
